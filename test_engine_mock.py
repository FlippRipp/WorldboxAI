import asyncio
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import backend.engine.llm as llm_module
from backend.engine.graph import EngineGraph
from backend.engine.llm import LLMService
from backend.engine.registry import ModuleRegistry


def _scenario_revision_engine():
    # Exercise the actual intro orchestration without loading modules or making
    # provider calls; the captured messages are what the provider would receive.
    engine = object.__new__(EngineGraph)
    engine.sdk = SimpleNamespace(ui=SimpleNamespace(
        emit_status=AsyncMock(), emit_reasoning_token=AsyncMock(),
    ))
    engine.llm = SimpleNamespace(
        reader_model="mock-reader",
        guarded_completion=AsyncMock(return_value='{"scenario_description": "Revised setting."}'),
        simple_completion=AsyncMock(return_value='{"scenario_description": "Revised setting."}'),
        generate_story_from_messages=AsyncMock(return_value={
            "content": "Revised opening.", "reasoning": "",
        }),
    )
    return engine


def _join_messages(messages, role=None):
    return "\n\n".join(
        m["content"] for m in messages if role is None or m.get("role") == role
    )


@pytest.mark.parametrize("revision_mode", [None, "strict"])
def test_scenario_revision_preserves_original_strict_prompts(revision_mode):
    engine = _scenario_revision_engine()
    scenario = {
        "scenario_description": "Original setting.",
        "starting_prompt": "Original opening.",
        "pending_modification_request": "Set it in winter.",
    }
    if revision_mode is not None:
        scenario["revision_mode"] = revision_mode
    state = {"scenario_data": scenario}

    asyncio.run(engine.generate_intro(state))

    description_call = engine.llm.guarded_completion.call_args
    assert description_call.kwargs["model"] == "mock-reader"
    description_messages = description_call.args[0]
    desc_sys = description_messages[0]["content"]
    desc_user = description_messages[1]["content"]
    assert "fiction-outline and scenario-specification editor" in desc_sys
    assert "keeping the same base premise, setting, and roughly the same length." in desc_sys
    assert "out-of-character creative direction" in desc_sys
    assert "second person, present tense" in desc_sys
    assert '"you"/"your" and "I"/"my" refer to' in desc_sys
    assert 'Output only valid JSON: {"scenario_description": "..."}' in desc_sys
    assert "<scenario_description>\nOriginal setting.\n</scenario_description>" in desc_sys
    assert "<requested_changes>\nSet it in winter.\n</requested_changes>" in desc_sys
    # Final user message stays a short neutral execution trigger (not the raw request).
    assert "Set it in winter." not in desc_user
    assert "Original setting." not in desc_user

    opening_messages = engine.llm.generate_story_from_messages.call_args.args[0]
    all_sys = _join_messages(opening_messages, role="system")
    all_user = _join_messages(opening_messages, role="user")
    assert "You are a creative storyteller in a text-based RPG." in opening_messages[0]["content"]
    assert "Describe the outcome of the player's action" not in all_sys
    assert "<scenario>\nRevised setting.\n</scenario>" in all_sys
    assert "<original_opening>\nOriginal opening.\n</original_opening>" in all_sys
    assert "<premise_direction>\nSet it in winter.\n</premise_direction>" in all_sys
    assert "<story_style>" in all_sys
    assert "second person, present tense" in all_sys
    assert "keeping the original's base situation, tone, structure, and approximate length" in all_sys
    assert "NEVER as wording to repeat or echo verbatim" in all_sys
    assert "sheltered girl" not in all_sys
    assert all_user == "Write the opening scene."


def test_flexible_revision_updates_description_before_adapting_opening():
    engine = _scenario_revision_engine()
    request = "Make the protagonist a rescue pilot on a distant planet."
    scenario = {
        "scenario_description": "A blacksmith owes the king a sword.",
        "starting_prompt": "You hammer a blade in the castle forge.",
        "pending_modification_request": request,
        "revision_mode": "flexible",
    }
    state = {"scenario_data": scenario}
    stream = AsyncMock()

    result = asyncio.run(engine.generate_intro(state, stream))

    description_call = engine.llm.guarded_completion.call_args
    description_messages = description_call.args[0]
    assert scenario["scenario_description"] in description_messages[0]["content"]
    assert request in description_messages[0]["content"]
    assert request not in description_messages[1]["content"]
    assert description_call.kwargs["response_format"] == {"type": "json_object"}
    opening_call = engine.llm.generate_story_from_messages.call_args
    opening_messages = opening_call.args[0]
    all_sys = _join_messages(opening_messages, role="system")
    all_user = _join_messages(opening_messages, role="user")
    assert "<scenario>\nRevised setting.\n</scenario>" in all_sys
    assert scenario["scenario_description"] not in all_sys
    assert scenario["starting_prompt"] in all_sys
    assert f"<premise_direction>\n{request}\n</premise_direction>" in all_sys
    assert request not in all_user
    assert all_user == "Write the opening scene."
    assert opening_call.args[1] is stream
    for instructions in (description_messages[0]["content"].lower(), all_sys.lower()):
        assert "priority" in instructions
        assert "coheren" in instructions
    assert "keeping the same base premise" not in description_messages[0]["content"]
    assert "keeping the original's base situation" not in all_sys
    assert result == {"content": "Revised opening.", "reasoning": ""}
    assert state["scenario_data"]["scenario_description"] == "Revised setting."
    assert state["scenario_data"]["starting_prompt"] == "Revised opening."
    assert state["scenario_data"]["revision_mode"] == "flexible"
    assert state["scenario_data"]["applied_modification_request"] == request
    assert "pending_modification_request" not in state["scenario_data"]
    # The engine revises the save's new copy, without changing the input record.
    assert scenario["starting_prompt"] == "You hammer a blade in the castle forge."
    assert scenario["pending_modification_request"] == request


@pytest.mark.parametrize("revision_mode", ["strict", "flexible"])
def test_revision_mode_without_request_keeps_literal_opening(revision_mode):
    engine = _scenario_revision_engine()
    stream = AsyncMock()
    state = {"scenario_data": {
        "scenario_description": "Original setting.",
        "starting_prompt": "Original opening.",
        "revision_mode": revision_mode,
        "pending_modification_request": "  ",
    }}

    result = asyncio.run(engine.generate_intro(state, stream))

    assert result == {"content": "Original opening.", "reasoning": ""}
    stream.assert_awaited_once_with("Original opening.")
    engine.llm.guarded_completion.assert_not_awaited()
    engine.llm.simple_completion.assert_not_awaited()
    engine.llm.generate_story_from_messages.assert_not_awaited()


def test_flexible_revision_with_empty_description_still_adapts_opening():
    engine = _scenario_revision_engine()
    state = {"scenario_data": {
        "scenario_description": "",
        "starting_prompt": "Original opening.",
        "revision_mode": "flexible",
        "pending_modification_request": "Set it in winter.",
    }}

    result = asyncio.run(engine.generate_intro(state))

    engine.llm.guarded_completion.assert_not_awaited()
    engine.llm.simple_completion.assert_not_awaited()
    engine.llm.generate_story_from_messages.assert_awaited_once()
    messages = engine.llm.generate_story_from_messages.call_args.args[0]
    assert "<premise_direction>\nSet it in winter.\n</premise_direction>" in _join_messages(messages, role="system")
    assert _join_messages(messages, role="user") == "Write the opening scene."
    assert result["content"] == "Revised opening."
    assert state["scenario_data"]["scenario_description"] == ""


def test_scenario_rewrite_uses_active_prompt_pipeline_and_preset_blocks():
    engine = _scenario_revision_engine()
    custom_pipeline = [
        {
            "id": "custom_preset_style",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Write in lush gothic prose for ${player_name}.", "st_macros": True},
        },
        {
            "id": "normal_only_block",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "generation_types": ["normal"],
            "config": {"text": "Normal-action preset directive."},
        },
        {
            "id": "continue_only_block",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "generation_types": ["continue"],
            "config": {"text": "Should NOT appear during opening rewrite."},
        },
        {
            "id": "player_character_context",
            "type": "character_context",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {},
        },
        {
            "id": "storyteller_task",
            "type": "static_text",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Describe the outcome of the player's action."},
        },
        {
            "id": "preset_depth_zero",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "chat_injection",
            "depth": 0,
            "order": 50,
            "config": {"text": "Show, never tell, character psychology."},
        },
    ]
    state = {
        "prompt_pipeline": custom_pipeline,
        "characters": {"default_player": {"name": "Sera", "personality": "Observant and guarded"}},
        "story_style": {"themes": "slow-burn mystery", "pacing": "deliberate"},
        "scenario_data": {
            "scenario_description": "A shrine atop a misty mountain.",
            "starting_prompt": "You step into the shrine.",
            "pending_modification_request": "the goddess is a sheltered girl",
            "revision_mode": "flexible",
        },
    }

    asyncio.run(engine.generate_intro(state))

    messages = engine.llm.generate_story_from_messages.call_args.args[0]
    all_text = _join_messages(messages)
    assert "Write in lush gothic prose for Sera." in messages[0]["content"]
    assert "Normal-action preset directive." in all_text
    assert "Should NOT appear during opening rewrite." not in all_text
    assert "Describe the outcome of the player's action." not in all_text
    assert "Observant and guarded" in all_text
    assert "Show, never tell, character psychology." in all_text
    assert "slow-burn mystery" in all_text
    assert "<premise_direction>\nthe goddess is a sheltered girl\n</premise_direction>" in _join_messages(messages, role="system")
    assert _join_messages(messages, role="user") == "Write the opening scene."
    # Depth-0 preset block and story_style land after the user message.
    user_idx = next(i for i, m in enumerate(messages) if m["role"] == "user")
    trailing = _join_messages(messages[user_idx + 1:])
    assert "Show, never tell, character psychology." in trailing
    assert "<story_style>" in trailing
    # Trace records storyteller_task replacement.
    by_id = {entry["id"]: entry for entry in state["last_prompt_trace"]}
    assert by_id["storyteller_task"]["skipped"] is True
    assert by_id["storyteller_task"]["reason"] == "replaced by opening scene task"


def test_default_intro_without_starting_prompt_uses_active_prompt_pipeline():
    engine = _scenario_revision_engine()
    custom_pipeline = [
        {
            "id": "custom_narrator",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Narrate like a gritty noir detective novel for ${player_name}."},
        },
        {
            "id": "world_rules_context",
            "type": "world_context",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {},
        },
        {
            "id": "player_character_context",
            "type": "character_context",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {},
        },
        {
            "id": "storyteller_task",
            "type": "static_text",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Describe the outcome of the player's action."},
        },
    ]
    state = {
        "prompt_pipeline": custom_pipeline,
        "characters": {"default_player": {"name": "Kael", "short_appearance": "Weathered coat"}},
        "world_data": {
            "rules": {"genre": "Noir Fantasy", "tone": "Grim"},
            "lore": {"world_name": "Cinderport", "premise": "A rain-slicked harbor city."},
        },
        "scenario_data": {
            "scenario_description": "A vanished courier leaves one brass key.",
            "starting_prompt": "",
            "themes": "conspiracy",
        },
        "start_preference": "Begin in a quiet dockside tavern.",
    }

    result = asyncio.run(engine.generate_intro(state))

    assert result == {"content": "Revised opening.", "reasoning": ""}
    messages = engine.llm.generate_story_from_messages.call_args.args[0]
    all_sys = _join_messages(messages, role="system")
    all_user = _join_messages(messages, role="user")
    assert "Narrate like a gritty noir detective novel for Kael." in messages[0]["content"]
    assert "Cinderport" in all_sys
    assert "Weathered coat" in all_sys
    assert "<scenario>\nA vanished courier leaves one brass key.\n</scenario>" in all_sys
    assert "conspiracy" in all_sys
    assert "Describe the outcome of the player's action." not in all_sys
    assert "<starting_preference>\nBegin in a quiet dockside tavern.\n</starting_preference>" in all_sys
    assert "without echoing its wording verbatim" in all_sys
    assert all_user == "Begin the story."


def test_opening_pipeline_respects_strict_post_processing_and_lorebook_without_engine_context():
    from backend.engine.settings_registry import SettingsRegistry

    engine = _scenario_revision_engine()
    settings = SettingsRegistry()
    settings.register("prompt.strict_post_processing", "toggle", True, is_global=True)
    engine.settings = settings
    engine.memory = SimpleNamespace(
        has_world_index=lambda: True,
        get_constant_lorebook_entries=lambda: [
            {"text": "Moonlight weakens iron wards.", "injection_depth": None},
            {"text": "Keep shrine terminology archaic.", "injection_depth": 0},
        ],
    )
    pipeline = [
        {
            "id": "main_preset",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Custom preset prose rules."},
        },
        {
            "id": "prefill",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "assistant",
            "placement": "chat_injection",
            "depth": 0,
            "config": {"text": "Assistant prefill text."},
        },
    ]
    state = {
        "prompt_pipeline": pipeline,
        "scenario_data": {
            "scenario_description": "A moonlit mountain shrine.",
            "starting_prompt": "You arrive at the shrine.",
            "pending_modification_request": "the goddess is a sheltered girl",
        },
    }

    asyncio.run(engine.generate_intro(state))

    messages = engine.llm.generate_story_from_messages.call_args.args[0]
    # Strict post-processing consolidates system blocks and ends with a user turn;
    # the raw modification request stays in system, keeping the final user turn clean.
    assert [m["role"] for m in messages] == ["system", "user"]
    assert "Custom preset prose rules." in messages[0]["content"]
    assert "Moonlight weakens iron wards." in messages[0]["content"]
    assert "<premise_direction>\nthe goddess is a sheltered girl\n</premise_direction>" in messages[0]["content"]
    assert "Assistant prefill text." not in _join_messages(messages)
    assert "Keep shrine terminology archaic." in messages[1]["content"]
    assert "<story_style>" in messages[1]["content"]
    assert "Write the opening scene." in messages[1]["content"]
    assert "the goddess is a sheltered girl" not in messages[1]["content"]
    assert "<!--" in messages[0]["content"]
    assert "Do NOT shoehorn off-screen characters" in messages[0]["content"]


def test_strip_html_comments_removes_hidden_notes_without_touching_prose():
    from backend.engine.graph import _strip_html_comments

    text = (
        "Rain taps on the shrine eaves.\n\n"
        "<!-- Hidden note: the goddess is a sheltered girl who has never left the sanctum. -->"
    )
    assert _strip_html_comments(text) == "Rain taps on the shrine eaves."
    assert _strip_html_comments("Opening prose.\n\n<!-- unclosed hidden note") == "Opening prose."
    assert _strip_html_comments("Plain prose without comments.") == "Plain prose without comments."


def set_env(name: str, value: str | None):
    if value is None:
        os.environ.pop(name, None)
    else:
        os.environ[name] = value


async def _mock_engine_turn():
    previous_mode = os.getenv("LLM_MODE")
    os.environ["LLM_MODE"] = "mock"

    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        registry = ModuleRegistry(os.path.join(base_dir, "modules"))
        registry.load_all_modules()

        with tempfile.TemporaryDirectory() as temp_dir:
            engine = EngineGraph(registry)
            engine.set_memory_path(os.path.join(temp_dir, "vector_index"))

            state = {
                "active_save_id": "mock_test",
                "input_text": "I inspect the room.",
                "module_data": {"wb_core_rpg": {"hp": 85, "max_hp": 85}},
                "module_configs": {"wb_core_rpg": {"progression_system": "xp"}},
                "characters": {},
                "current_context": [],
                "history": [],
                "chat_messages": [],
                "turn": 0,
            }

            try:
                result = await engine.app.ainvoke(state)
                assert result["turn"] == 1
                assert result["history"][-1].startswith("Mock outcome:")
                assert result["module_data"]["wb_core_rpg"]["hp"] == 85
                print("Mock engine turn test passed.")
            finally:
                # Windows: the open SQLite handle would make the temp dir
                # cleanup fail with PermissionError.
                engine.close_memory()
    finally:
        set_env("LLM_MODE", previous_mode)


def test_mock_engine_turn():
    asyncio.run(_mock_engine_turn())


async def _turn_output_carries_retrieval_tracking():
    # LangGraph drops node-returned keys that aren't declared in the WorldState
    # schema, which silently killed retrieval tracking once before. Pin that
    # the tracking keys survive ainvoke into the final state.
    previous_mode = os.getenv("LLM_MODE")
    os.environ["LLM_MODE"] = "mock"

    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
        registry = ModuleRegistry(os.path.join(base_dir, "modules"))
        registry.load_all_modules()

        with tempfile.TemporaryDirectory() as temp_dir:
            engine = EngineGraph(registry)
            engine.set_memory_path(os.path.join(temp_dir, "vector_index"))

            try:
                await engine.ensure_memory()
                engine.memory.add_story_summary(
                    tier="chapter", seq=1, start_turn=0, end_turn=0,
                    title="Arrival", summary="Arrived in the harbor town.", created_turn=1,
                )
                engine.memory.init_world_index(os.path.join(temp_dir, "world_index"))
                await engine.memory.embed_world(
                    {"lore": {"premise": "A quiet harbor town."}}, engine.llm)

                state = {
                    "active_save_id": "mock_test",
                    "input_text": "I inspect the room.",
                    "module_data": {},
                    "module_configs": {},
                    "characters": {},
                    "current_context": [],
                    "history": [],
                    "chat_messages": [],
                    "turn": 1,
                }
                result = await engine.app.ainvoke(state)

                assert result["last_context_query"] == "I inspect the room."
                assert result["last_retrieved_memory_ids"] == []
                assert len(result["last_retrieved_world_ids"]) > 0
                assert len(result["story_summaries"]) == 1
                assert result["summary_covered_through_turn"] == 0
            finally:
                engine.close_memory()
    finally:
        set_env("LLM_MODE", previous_mode)


def test_turn_output_carries_retrieval_tracking():
    asyncio.run(_turn_output_carries_retrieval_tracking())


async def _reader_fallback_on_malformed_json():
    previous_mode = os.getenv("LLM_MODE")
    original_acompletion = llm_module.acompletion

    class Message:
        content = "not json"

    class Choice:
        message = Message()

    class Response:
        choices = [Choice()]

    async def fake_acompletion(**kwargs):
        return Response()

    try:
        os.environ["LLM_MODE"] = "live"
        llm_module.acompletion = fake_acompletion

        service = LLMService()
        result = await service.extract_mutations("A malformed response should not crash.", {"wb_test": {"hp_change": "integer"}})
        assert result == {}
        print("Reader malformed JSON fallback test passed.")
    finally:
        llm_module.acompletion = original_acompletion
        set_env("LLM_MODE", previous_mode)


def test_reader_fallback_on_malformed_json():
    asyncio.run(_reader_fallback_on_malformed_json())


async def _reader_context_is_included_in_prompt():
    # A dedicated reader call passes pre-turn context; it must land in the
    # extraction prompt, before the story text it is meant to disambiguate.
    previous_mode = os.getenv("LLM_MODE")
    original_acompletion = llm_module.acompletion
    captured = {}

    class Message:
        content = "{}"

    class Choice:
        message = Message()

    class Response:
        choices = [Choice()]

    async def fake_acompletion(**kwargs):
        captured["messages"] = kwargs.get("messages")
        return Response()

    try:
        os.environ["LLM_MODE"] = "live"
        llm_module.acompletion = fake_acompletion

        service = LLMService()
        await service.extract_mutations(
            "The hero walks north.", {"wb_test": {"moved": "boolean"}},
            context="PRE-TURN CONTEXT")
        prompt = captured["messages"][-1]["content"]
        assert "PRE-TURN CONTEXT" in prompt
        assert prompt.index("PRE-TURN CONTEXT") < prompt.index("The hero walks north.")
        print("Reader context in prompt test passed.")
    finally:
        llm_module.acompletion = original_acompletion
        set_env("LLM_MODE", previous_mode)


def test_reader_context_is_included_in_prompt():
    asyncio.run(_reader_context_is_included_in_prompt())


async def _storyteller_stream_failure_uses_non_stream_fallback():
    previous_mode = os.getenv("LLM_MODE")
    previous_retry_delay = os.getenv("LLM_PROVIDER_RETRY_DELAY_SECONDS")
    original_acompletion = llm_module.acompletion

    class FailingStream:
        def __aiter__(self):
            return self

        async def __anext__(self):
            raise RuntimeError("503 Service Unavailable")

    class Message:
        content = "Fallback story completed."

    class Choice:
        message = Message()
        finish_reason = "stop"

    class Response:
        choices = [Choice()]

    async def fake_acompletion(**kwargs):
        if kwargs.get("stream"):
            return FailingStream()
        return Response()

    try:
        os.environ["LLM_MODE"] = "live"
        os.environ["LLM_PROVIDER_RETRY_DELAY_SECONDS"] = "0"
        llm_module.acompletion = fake_acompletion

        streamed_tokens = []

        async def stream_token(token: str):
            streamed_tokens.append(token)

        service = LLMService()
        story = await service.generate_story_from_messages(
            [{"role": "user", "content": "Test fallback."}],
            streaming_callback=stream_token,
        )

        assert story["content"] == "Fallback story completed."
        assert streamed_tokens == []
        print("Storyteller stream fallback test passed.")
    finally:
        llm_module.acompletion = original_acompletion
        set_env("LLM_MODE", previous_mode)
        set_env("LLM_PROVIDER_RETRY_DELAY_SECONDS", previous_retry_delay)


async def run_all_tests():
    await _mock_engine_turn()
    await _reader_fallback_on_malformed_json()
    await _storyteller_stream_failure_uses_non_stream_fallback()


def test_storyteller_stream_failure_uses_non_stream_fallback():
    asyncio.run(_storyteller_stream_failure_uses_non_stream_fallback())


if __name__ == "__main__":
    asyncio.run(run_all_tests())
