import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from backend.engine.graph import EngineGraph
from backend.engine.memory import MemoryManager
from backend.engine.prompt_pipeline import PromptCompiler, default_prompt_pipeline
from backend.engine.registry import ModuleRegistry
from backend.engine.story_summarizer import (
    StorySummarizer,
    build_summary_messages,
    render_story_summaries,
    segment_chat_turns,
)


def _make_chat_messages(num_turns: int, *, include_opening: bool = True, continue_turns: set[int] | None = None):
    continue_turns = continue_turns or set()
    msgs = []
    if include_opening:
        msgs.append({"role": "ai", "content": "Opening scene at the misty harbor."})
    for t in range(1, num_turns + 1):
        if t not in continue_turns:
            msgs.append({"role": "user", "content": f"Player action on turn {t}."})
        msgs.append({"role": "ai", "content": f"Narrator outcome for turn {t} with concrete plot beats."})
    return msgs


# ── Storage & cascading rollback ─────────────────────────────────────────────

def test_story_summaries_crud_and_cascading_rollback(tmp_path):
    mm = MemoryManager(str(tmp_path / "memory"), embedding_dim=3)
    try:
        # 5 chapters (turns 0..20)
        ch1 = mm.add_story_summary(tier="chapter", seq=1, start_turn=0, end_turn=4, title="Ch1", summary="S1", created_turn=8)
        ch2 = mm.add_story_summary(tier="chapter", seq=2, start_turn=5, end_turn=8, title="Ch2", summary="S2", created_turn=12)
        ch3 = mm.add_story_summary(tier="chapter", seq=3, start_turn=9, end_turn=12, title="Ch3", summary="S3", created_turn=16)
        ch4 = mm.add_story_summary(tier="chapter", seq=4, start_turn=13, end_turn=16, title="Ch4", summary="S4", created_turn=20)
        ch5 = mm.add_story_summary(tier="chapter", seq=5, start_turn=17, end_turn=20, title="Ch5", summary="S5", created_turn=24)

        act1 = mm.add_story_summary(tier="act", seq=1, start_turn=0, end_turn=16, title="Act1", summary="A1", created_turn=24)
        mm.mark_summaries_compacted([ch1["id"], ch2["id"], ch3["id"], ch4["id"]], act1["id"])

        active = mm.get_active_story_summaries()
        assert [(s["tier"], s["seq"]) for s in active] == [("act", 1), ("chapter", 5)]
        assert mm.get_last_summarized_turn() == 20

        # Editing updates title and summary cleanly
        updated = mm.update_story_summary(ch5["id"], title="Ch5 Edited", summary="S5 Edited")
        assert updated["title"] == "Ch5 Edited"
        assert updated["summary"] == "S5 Edited"

        # Rolling back to turn 14 deletes Act 1 (0..16), Chapter 4 (13..16), Chapter 5 (17..20)
        # and un-archives Chapters 1..3 cleanly!
        mm.rollback_memories(target_turn=14)
        after_rb = mm.get_active_story_summaries()
        assert [(s["tier"], s["seq"]) for s in after_rb] == [
            ("chapter", 1), ("chapter", 2), ("chapter", 3)
        ]
        assert mm.get_last_summarized_turn() == 12

        # Deleting a parent restores its children
        act_again = mm.add_story_summary(tier="act", seq=2, start_turn=0, end_turn=12, title="Act2", summary="A2", created_turn=16)
        mm.mark_summaries_compacted([ch1["id"], ch2["id"], ch3["id"]], act_again["id"])
        assert [s["id"] for s in mm.get_active_story_summaries()] == [act_again["id"]]

        assert mm.delete_story_summary(act_again["id"]) is True
        assert [(s["tier"], s["seq"]) for s in mm.get_active_story_summaries()] == [
            ("chapter", 1), ("chapter", 2), ("chapter", 3)
        ]
    finally:
        mm.close()


# ── Turn segmentation ────────────────────────────────────────────────────────

def test_segment_chat_turns_handles_opening_continue_and_commands():
    msgs = [
        {"role": "ai", "content": "Opening narration."},
        {"role": "user", "content": "/inventory", "meta": {"command": "inventory"}},
        {"role": "system", "content": "Sword x1", "meta": {"command": "inventory"}},
        {"role": "user", "content": "I check the dock."},
        {"role": "ai", "content": "Turn 1 narration."},
        # Empty Continue turn (no user message)
        {"role": "ai", "content": "Turn 2 continuation."},
        {"role": "user", "content": "I talk to the captain."},
        {"role": "ai", "content": "Turn 3 narration."},
    ]
    turns, trailing = segment_chat_turns(msgs)
    assert trailing == []
    assert [t["turn"] for t in turns] == [0, 1, 2, 3]
    assert turns[0]["is_opening"] is True
    assert len(turns[1]["messages"]) == 2
    assert len(turns[2]["messages"]) == 1  # Continue turn
    assert turns[2]["messages"][0]["role"] == "assistant"


# ── Refusal-resistant prompt framing ─────────────────────────────────────────

def test_summary_prompt_places_story_content_in_system_and_instruction_in_user():
    source_excerpt = "UNIQUE_STORY_CONTENT_XYZ: Elena confronted the smugglers at the red warehouse."
    prior_context = "PRIOR_CONTEXT_ABC: Earlier, Elena stole the ledger."

    for tier in ("chapter", "act", "arc"):
        messages = build_summary_messages(
            tier=tier,
            seq=1,
            start_turn=0,
            end_turn=4,
            source_text=source_excerpt,
            prior_context=prior_context,
            voice_note="Second person, present tense; protagonist is Elena.",
        )
        assert len(messages) == 2
        assert messages[0]["role"] == "system"
        assert messages[1]["role"] == "user"

        sys_text = messages[0]["content"]
        user_text = messages[1]["content"]

        # All story prose / excerpts must live in the system message, NEVER in the user message.
        assert "UNIQUE_STORY_CONTENT_XYZ" in sys_text
        assert "PRIOR_CONTEXT_ABC" in sys_text
        assert "UNIQUE_STORY_CONTENT_XYZ" not in user_text
        assert "PRIOR_CONTEXT_ABC" not in user_text

        # Neutral editorial role framing without jailbreak language.
        assert "neutral continuity archivist" in sys_text.lower()
        assert "jailbreak" not in sys_text.lower()
        assert "ignore previous" not in sys_text.lower()


# ── Sawtooth compaction, backlog catch-up, and 3-tier rollup ─────────────────

def test_hierarchical_compaction_chapter_act_arc_and_backlog_catchup(tmp_path):
    async def _run():
        registry = ModuleRegistry(str(tmp_path / "empty_modules"))
        engine = EngineGraph(registry)
        engine.llm.mode = "mock"
        engine.set_memory_path(str(tmp_path / "memory"))
        await engine.ensure_memory()

        # Configure compact thresholds to verify all 3 tiers quickly:
        # keep_recent=4, chapter_size=2, chapters_per_act=2, acts_per_arc=2
        await engine.settings.set("memory.keep_recent_turns", 4)
        await engine.settings.set("memory.chapter_size", 2)
        await engine.settings.set("memory.chapters_per_act", 2)
        await engine.settings.set("memory.acts_per_arc", 2)

        try:
            # At turn 5: max_eligible = 5 - 4 = 1 (< chapter_size 2) -> no chapter yet
            state_5 = {"active_save_id": "s1", "turn": 5, "chat_messages": _make_chat_messages(5)}
            assert await engine.summarizer.compact_state(state_5) == []

            # At turn 6: max_eligible = 2 -> Chapter 1 covers Opening..Turn 2
            state_6 = {"active_save_id": "s1", "turn": 6, "chat_messages": _make_chat_messages(6)}
            created_6 = await engine.summarizer.compact_state(state_6)
            assert len(created_6) == 1
            assert (created_6[0]["tier"], created_6[0]["start_turn"], created_6[0]["end_turn"]) == ("chapter", 0, 2)

            # At turn 7: only 1 new eligible turn (turn 3) -> sawtooth stays steady (no compaction)
            state_7 = {"active_save_id": "s1", "turn": 7, "chat_messages": _make_chat_messages(7)}
            assert await engine.summarizer.compact_state(state_7) == []

            # Simulate jumping into a mid-story save at turn 18 (backlog catch-up!):
            # max_eligible = 14 -> Chapters 2..7 (turns 3..14) created,
            # Chapters 1..2 -> Act 1 (0..4), Chapters 3..4 -> Act 2 (5..8), Chapters 5..6 -> Act 3 (9..12),
            # leaving Chapter 7 (13..14) vivid!
            # And with 3 active Acts (>= acts_per_arc + 1 = 3), Acts 1..2 -> Arc 1 (0..8),
            # leaving Act 3 (9..12) detailed!
            state_18 = {"active_save_id": "s1", "turn": 18, "chat_messages": _make_chat_messages(18)}
            await engine.summarizer.compact_state(state_18)

            active = engine.memory.get_active_story_summaries()
            assert [(s["tier"], s["start_turn"], s["end_turn"]) for s in active] == [
                ("arc", 0, 8),
                ("act", 9, 12),
                ("chapter", 13, 14),
            ]
            assert engine.memory.get_last_summarized_turn() == 14

            # Regenerating both a Chapter and an Act works from stored source/children
            ch7 = active[-1]
            regen_ch = await engine.summarizer.regenerate_summary(ch7["id"], state_18)
            assert regen_ch is not None and regen_ch["id"] == ch7["id"]
            act3 = active[1]
            regen_act = await engine.summarizer.regenerate_summary(act3["id"], state_18)
            assert regen_act is not None and regen_act["id"] == act3["id"]
        finally:
            engine.close_memory()

    asyncio.run(_run())


def test_background_summarizer_respects_rollback_cancellation(tmp_path):
    async def _run():
        registry = ModuleRegistry(str(tmp_path / "empty_modules"))
        engine = EngineGraph(registry)
        engine.llm.mode = "mock"
        engine.set_memory_path(str(tmp_path / "memory"))
        await engine.ensure_memory()

        # Make guarded_completion pause so we can cancel mid-flight via rollback_memory
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_guarded(messages, **kwargs):
            started.set()
            await release.wait()
            return json.dumps({"title": "Late Chapter", "summary": "Should never persist."})

        engine.llm.mode = "live"
        engine.llm.guarded_completion = slow_guarded

        try:
            state = {"active_save_id": "s1", "turn": 8, "chat_messages": _make_chat_messages(8)}
            task = engine.summarizer.schedule_background(state)
            assert task is not None
            await asyncio.wait_for(started.wait(), timeout=2.0)

            # Rollback cancels background task & bumps epoch
            engine.rollback_memory(4)
            release.set()
            try:
                await task
            except asyncio.CancelledError:
                pass

            assert engine.memory.list_story_summaries() == []
        finally:
            engine.close_memory()

    asyncio.run(_run())


# ── PromptCompiler integration & handoff ─────────────────────────────────────

def test_prompt_compiler_renders_story_summary_and_trims_covered_turns():
    compiler = PromptCompiler()
    summaries = [
        {"id": "a1", "tier": "arc", "seq": 1, "start_turn": 0, "end_turn": 4, "title": "The Harbor", "summary": "Arrived at the harbor and met Captain Mara."},
    ]
    state = {
        "input_text": "I open the warehouse door.",
        "chat_messages": _make_chat_messages(8),
        "story_summaries": summaries,
        "summary_covered_through_turn": 4,
    }

    compiled = compiler.compile(state)
    messages = compiled["messages"]
    summary_msgs = [m for m in messages if "<story_summary>" in m["content"]]
    assert len(summary_msgs) == 1
    assert "[Arc 1: The Harbor (Opening–Turn 4)]" in summary_msgs[0]["content"]
    assert "Captain Mara" in summary_msgs[0]["content"]

    # Chat history should only contain turns 5..8 (not opening or turns 1..4)
    joined_non_summary = "\n".join(m["content"] for m in messages if "<story_summary>" not in m["content"])
    assert "Opening scene at the misty harbor." not in joined_non_summary
    assert "Player action on turn 4." not in joined_non_summary
    assert "Player action on turn 5." in joined_non_summary
    assert "Narrator outcome for turn 8" in joined_non_summary

    # Legacy pipeline without an explicit story_summary block still auto-injects it
    legacy_pipeline = [b for b in default_prompt_pipeline() if b["type"] != "story_summary"]
    compiled_legacy = compiler.compile(state, pipeline=legacy_pipeline)
    assert any("<story_summary>" in m["content"] for m in compiled_legacy["messages"])
    trace_by_id = {e["id"]: e for e in compiled_legacy["trace"]}
    assert trace_by_id["engine_story_summary"]["message_index"] < trace_by_id["chat_history"]["message_index"]

    # Explicitly disabling story_summary keeps full chat_history untrimmed
    disabled_pipeline = default_prompt_pipeline()
    for b in disabled_pipeline:
        if b["type"] == "story_summary":
            b["enabled"] = False
    compiled_disabled = compiler.compile(state, pipeline=disabled_pipeline)
    assert not any("<story_summary>" in m["content"] for m in compiled_disabled["messages"])
    all_text = "\n".join(m["content"] for m in compiled_disabled["messages"])
    assert "Opening scene at the misty harbor." in all_text
    assert "Player action on turn 1." in all_text


def test_story_summary_stays_above_chat_history_when_cache_dynamic_state_bottom_enabled():
    compiler = PromptCompiler()
    state = {
        "input_text": "I step forward.",
        "current_context": ["<wb_worldgen>Dockside</wb_worldgen>"],
        "chat_messages": _make_chat_messages(8),
        "story_summaries": [
            {"id": "c1", "tier": "chapter", "seq": 1, "start_turn": 0, "end_turn": 4, "title": "Arrival", "summary": "Reached the docks."}
        ],
        "summary_covered_through_turn": 4,
    }
    compiled = compiler.compile(state, cache_dynamic_state_bottom=True)
    trace = {e["id"]: e for e in compiled["trace"]}
    assert trace["story_summary"]["message_index"] < trace["chat_history"]["message_index"]
    assert trace["engine_context"]["message_index"] > trace["chat_history"]["message_index"]


# ── EngineGraph replaces story RAG completely ────────────────────────────────

def test_gather_context_replaces_story_rag_with_hierarchical_summaries(tmp_path):
    async def _run():
        registry = ModuleRegistry(str(tmp_path / "empty_modules"))
        engine = EngineGraph(registry)
        engine.llm.mode = "mock"
        engine.set_memory_path(str(tmp_path / "memory"))
        await engine.ensure_memory()

        try:
            # Even if legacy rows or NPC notes exist in `memories`, story RAG must not inject <rag_memories>.
            vec = await engine.llm.get_embedding("An old NPC note")
            engine.memory.add_memory(vec, "An old NPC note", turn=1, importance=6)
            engine.memory.add_story_summary(
                tier="chapter", seq=1, start_turn=0, end_turn=4,
                title="Opening Deals", summary="Made a pact with Mara at the pier.", created_turn=8,
            )

            state = {
                "active_save_id": "s1",
                "input_text": "I ask Mara about the pact.",
                "module_data": {},
                "module_configs": {},
                "characters": {},
                "current_context": [],
                "history": [],
                "chat_messages": _make_chat_messages(8),
                "turn": 8,
            }
            gathered = await engine.gather_context_node(state)
            assert gathered["last_retrieved_memory_ids"] == []
            assert not any("<rag_memories>" in c for c in gathered["current_context"])
            assert len(gathered["story_summaries"]) == 1
            assert gathered["summary_covered_through_turn"] == 4
        finally:
            engine.close_memory()

    asyncio.run(_run())


# ── REST API endpoints ───────────────────────────────────────────────────────

def test_story_summaries_api_endpoints(tmp_path, monkeypatch):
    import backend.api.server as server

    prev_mode = server.engine.llm.mode
    prev_path = server.engine.memory_db_path
    prev_mem = server.engine.memory
    prev_state = server.session_manager.state
    prev_save_id = server.session_manager.active_save_id

    try:
        server.engine.llm.mode = "mock"
        server.engine.memory = MemoryManager(str(tmp_path / "memory"), embedding_dim=3)
        server.engine.memory_db_path = str(tmp_path / "memory")
        server.session_manager.active_save_id = None
        server.session_manager.state = {
            "active_save_id": "api_summary_test",
            "turn": 8,
            "chat_messages": _make_chat_messages(8),
            "characters": {"default_player": {"name": "Elena"}},
        }

        async def _always_ready():
            return True

        monkeypatch.setattr(server, "_ensure_browsing_memory", _always_ready)

        client = TestClient(server.app)

        # Initially empty
        r0 = client.get("/api/session/summaries")
        assert r0.status_code == 200
        assert r0.json()["summaries"] == []

        # Manual compact builds Chapter 1 (Opening..Turn 4)
        r1 = client.post("/api/session/summaries/compact")
        assert r1.status_code == 200
        body = r1.json()
        assert len(body["created"]) == 1
        sid = body["created"][0]["id"]
        assert body["covered_through_turn"] == 4

        # Edit
        r2 = client.put(f"/api/session/summaries/{sid}", json={"title": "Edited Title", "summary": "Edited body."})
        assert r2.status_code == 200
        assert r2.json()["summary"]["title"] == "Edited Title"
        assert r2.json()["summary"]["summary"] == "Edited body."

        # Empty summary rejected
        assert client.put(f"/api/session/summaries/{sid}", json={"summary": "   "}).status_code == 400

        # Regenerate
        r3 = client.post(f"/api/session/summaries/{sid}/regenerate")
        assert r3.status_code == 200
        assert "Mock chapter summary" in r3.json()["summary"]["summary"]

        # Delete
        r4 = client.delete(f"/api/session/summaries/{sid}")
        assert r4.status_code == 200
        assert client.get("/api/session/summaries").json()["summaries"] == []
    finally:
        server.engine.close_memory()
        server.engine.llm.mode = prev_mode
        server.engine.memory_db_path = prev_path
        server.engine.memory = prev_mem
        server.session_manager.state = prev_state
        server.session_manager.active_save_id = prev_save_id
