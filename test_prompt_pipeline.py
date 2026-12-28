import asyncio
import os
import tempfile

from backend.engine.graph import EngineGraph
from backend.engine.prompt_pipeline import (
    DEFAULT_CONTINUE_PROMPT,
    FOLDED_USER_INPUT_CONTINUE_PROMPT,
    PromptCompiler,
    PromptPipelineValidationError,
    build_auto_player_action_prompt,
    render_story_style,
)
from backend.engine.registry import ModuleRegistry


def test_default_pipeline_compiles_messages():
    compiler = PromptCompiler()
    compiled = compiler.compile({
        "input_text": "I open the iron door.",
        "current_context": ["<room>There is a locked chest.</room>"],
        "chat_messages": [],
    })

    messages = compiled["messages"]
    assert messages[0]["role"] == "system"
    assert "creative storyteller" in messages[0]["content"]
    assert messages[1]["role"] == "system"
    assert "Current Game State:" in messages[1]["content"]
    assert "locked chest" in messages[1]["content"]
    assert messages[-1] == {"role": "user", "content": "I open the iron door."}
    assert [entry["id"] for entry in compiled["trace"]] == [
        "core_narrator_rules",
        "world_rules_context",
        "player_character_context",
        "engine_context",
        "storyteller_task",
        "story_summary",
        "chat_history",
    ]
    print("Default prompt pipeline compile test passed.")


def _history_pipeline(max_turns=None, enabled=True, extra_blocks=None, history_position=-1):
    blocks = [
        {
            "id": "rules",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Narrate tersely."},
        },
        {
            "id": "chat_history",
            "type": "chat_history",
            "source": "engine",
            "enabled": enabled,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"max_turns": max_turns},
        },
    ]
    if extra_blocks:
        blocks.extend(extra_blocks)
    if history_position != -1:
        block = blocks.pop(1)
        blocks.insert(history_position, block)
    return blocks


def _three_turn_state():
    return {
        "input_text": "I order a drink.",
        "chat_messages": [
            {"role": "user", "content": "I enter the city."},
            {"role": "ai", "content": "The gates creak open."},
            {"role": "user", "content": "I find the market."},
            {"role": "ai", "content": "Stalls crowd the square."},
            {"role": "user", "content": "I walk into the tavern."},
            {"role": "ai", "content": "The barkeep glares at you."},
        ],
    }


def test_chat_history_block_limits_turns():
    compiler = PromptCompiler()
    compiled = compiler.compile(_three_turn_state(), _history_pipeline(max_turns=2))
    contents = [message["content"] for message in compiled["messages"]]

    assert contents == [
        "Narrate tersely.",
        "I find the market.",
        "Stalls crowd the square.",
        "I walk into the tavern.",
        "The barkeep glares at you.",
        "I order a drink.",
    ]

    # A cap larger than the transcript keeps everything.
    compiled = compiler.compile(_three_turn_state(), _history_pipeline(max_turns=10))
    assert len(compiled["messages"]) == 8

    # Zero turns drops the transcript but keeps the player input.
    compiled = compiler.compile(_three_turn_state(), _history_pipeline(max_turns=0))
    contents = [message["content"] for message in compiled["messages"]]
    assert contents == ["Narrate tersely.", "I order a drink."]
    print("Chat history turn limit test passed.")


def test_disabled_chat_history_block_omits_transcript():
    compiler = PromptCompiler()
    compiled = compiler.compile(_three_turn_state(), _history_pipeline(enabled=False))
    contents = [message["content"] for message in compiled["messages"]]

    assert contents == ["Narrate tersely.", "I order a drink."]
    by_id = {entry["id"]: entry for entry in compiled["trace"]}
    assert by_id["chat_history"]["skipped"]
    assert by_id["chat_history"]["reason"] == "disabled"
    print("Disabled chat history block test passed.")


def test_pipeline_without_chat_history_block_keeps_legacy_order():
    # Saved pipelines predating the chat_history block still get the full
    # transcript appended after the system blocks.
    compiler = PromptCompiler()
    pipeline = [block for block in _history_pipeline() if block["type"] != "chat_history"]
    compiled = compiler.compile(_three_turn_state(), pipeline)
    contents = [message["content"] for message in compiled["messages"]]

    assert contents[0] == "Narrate tersely."
    assert contents[1] == "I enter the city."
    assert contents[-1] == "I order a drink."
    assert len(contents) == 8
    print("Legacy pipeline without chat history block test passed.")


def test_chat_history_block_position_moves_transcript():
    compiler = PromptCompiler()
    post_history_block = {
        "id": "post_history_note",
        "type": "static_text",
        "source": "user",
        "enabled": True,
        "role_type": "system",
        "placement": "system_relative",
        "depth": None,
        "config": {"text": "Answer in strict prose."},
    }
    pipeline = _history_pipeline(max_turns=1, extra_blocks=[post_history_block], history_position=1)
    compiled = compiler.compile(_three_turn_state(), pipeline)
    contents = [message["content"] for message in compiled["messages"]]

    assert contents == [
        "Narrate tersely.",
        "I walk into the tavern.",
        "The barkeep glares at you.",
        "Answer in strict prose.",
        "I order a drink.",
    ]
    print("Chat history block position test passed.")


def test_chat_history_block_validation():
    compiler = PromptCompiler()

    for bad_config in [{"max_turns": -1}, {"max_turns": "five"}, {"max_turns": True}]:
        try:
            compiler.normalize_pipeline(_history_pipeline()[:1] + [
                {
                    "id": "chat_history",
                    "type": "chat_history",
                    "role_type": "system",
                    "placement": "system_relative",
                    "config": bad_config,
                }
            ])
        except PromptPipelineValidationError:
            continue
        raise AssertionError(f"Invalid chat history config was not rejected: {bad_config}")

    try:
        compiler.normalize_pipeline([
            {
                "id": "history_a",
                "type": "chat_history",
                "role_type": "system",
                "placement": "system_relative",
                "config": {},
            },
            {
                "id": "history_b",
                "type": "chat_history",
                "role_type": "system",
                "placement": "system_relative",
                "config": {},
            },
        ])
    except PromptPipelineValidationError:
        print("Chat history block validation test passed.")
        return
    raise AssertionError("Duplicate chat history blocks were not rejected.")


def test_chat_injection_depth_and_veto_order():
    compiler = PromptCompiler()
    pipeline = [
        {
            "id": "rules",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Narrate tersely."},
        },
        {
            "id": "combat_state",
            "type": "static_text",
            "source": "module:wb_core_rpg",
            "enabled": True,
            "role_type": "system",
            "placement": "chat_injection",
            "depth": 1,
            "config": {"text": "<rpg_state>{\"hp\": 15}</rpg_state>"},
        },
    ]
    state = {
        "input_text": "I order a drink.",
        "chat_messages": [
            {"role": "user", "content": "I walk into the tavern."},
            {"role": "ai", "content": "The barkeep glares at you."},
        ],
    }

    compiled = compiler.compile(state, pipeline, validation_veto="Rule: correct the impossible purchase.")
    contents = [message["content"] for message in compiled["messages"]]

    assert contents == [
        "Narrate tersely.",
        "I walk into the tavern.",
        "The barkeep glares at you.",
        "<rpg_state>{\"hp\": 15}</rpg_state>",
        "I order a drink.",
        "Rule: correct the impossible purchase.",
    ]
    assert compiled["messages"][-1]["role"] == "system"
    print("Chat injection depth and veto order test passed.")


def _injection_block(block_id, text, depth, order=None):
    block = {
        "id": block_id,
        "type": "static_text",
        "source": "user",
        "enabled": True,
        "role_type": "system",
        "placement": "chat_injection",
        "depth": depth,
        "config": {"text": text},
    }
    if order is not None:
        block["order"] = order
    return block


def test_same_depth_injections_follow_insertion_order():
    # Two blocks at the same depth: the configured order decides which comes
    # first (lower = earlier), overriding their pipeline positions.
    compiler = PromptCompiler()
    pipeline = [
        _injection_block("late", "Comes second.", depth=1, order=200),
        _injection_block("early", "Comes first.", depth=1, order=50),
    ]
    state = {
        "input_text": "I order a drink.",
        "chat_messages": [
            {"role": "user", "content": "I walk into the tavern."},
            {"role": "ai", "content": "The barkeep glares at you."},
        ],
    }

    compiled = compiler.compile(state, pipeline)
    contents = [message["content"] for message in compiled["messages"]]
    assert contents == [
        "I walk into the tavern.",
        "The barkeep glares at you.",
        "Comes first.",
        "Comes second.",
        "I order a drink.",
    ]

    # The trace records each injection's order and final position.
    by_id = {entry["id"]: entry for entry in compiled["trace"]}
    assert by_id["early"]["order"] == 50
    assert by_id["late"]["order"] == 200
    assert by_id["early"]["message_index"] == 2
    assert by_id["late"]["message_index"] == 3

    # Without explicit orders both default to 100 and pipeline order wins.
    compiled = compiler.compile(state, [
        _injection_block("first", "Pipeline first.", depth=1),
        _injection_block("second", "Pipeline second.", depth=1),
    ])
    contents = [message["content"] for message in compiled["messages"]]
    assert contents.index("Pipeline first.") + 1 == contents.index("Pipeline second.")
    print("Same-depth insertion order test passed.")


def test_injection_depth_counts_chat_messages_not_other_injections():
    # Depth is measured against the actual chat (history + current input);
    # injections never shift each other's target slots.
    compiler = PromptCompiler()
    pipeline = [
        _injection_block("bottom", "At the very bottom.", depth=0),
        _injection_block("above_input", "Above the player's input.", depth=1),
    ]
    state = {
        "input_text": "I order a drink.",
        "chat_messages": [
            {"role": "user", "content": "I walk into the tavern."},
            {"role": "ai", "content": "The barkeep glares at you."},
        ],
    }

    compiled = compiler.compile(state, pipeline)
    contents = [message["content"] for message in compiled["messages"]]
    assert contents == [
        "I walk into the tavern.",
        "The barkeep glares at you.",
        "Above the player's input.",
        "I order a drink.",
        "At the very bottom.",
    ]
    print("Injection depth vs other injections test passed.")


def test_invalid_injection_order_rejected():
    compiler = PromptCompiler()
    try:
        compiler.normalize_pipeline([
            _injection_block("bad", "Text.", depth=1, order="high"),
        ])
    except PromptPipelineValidationError:
        pass
    else:
        raise AssertionError("Non-integer injection order was not rejected.")

    # system_relative blocks carry no order; chat injections default to 100.
    normalized = compiler.normalize_pipeline([
        {
            "id": "rules", "type": "static_text", "source": "user", "enabled": True,
            "role_type": "system", "placement": "system_relative", "depth": None,
            "config": {"text": "Narrate tersely."},
        },
        _injection_block("inj", "Text.", depth=1),
    ])
    assert normalized[0]["order"] is None
    assert normalized[1]["order"] == 100
    print("Injection order validation test passed.")


def test_st_import_carries_injection_order():
    from backend.engine.st_importer import SillyTavernImporter

    result = SillyTavernImporter().import_preset({
        "prompts": [
            {"identifier": "inj", "name": "Injected", "content": "Stay terse.",
             "injection_position": 1, "injection_depth": 2, "injection_order": 42},
            {"identifier": "sys", "name": "System", "content": "Main prompt."},
        ],
        "prompt_order": [],
    })
    blocks = {b["id"]: b for b in result["blocks"]}
    assert blocks["inj"]["placement"] == "chat_injection"
    assert blocks["inj"]["depth"] == 2
    assert blocks["inj"]["order"] == 42
    assert blocks["sys"]["placement"] == "system_relative"
    assert blocks["sys"]["order"] is None
    print("ST import injection order test passed.")


def test_st_import_preserves_disabled_prompts_with_matching_display_names():
    from copy import deepcopy
    from backend.engine.st_importer import SillyTavernImporter

    first_id = "019f62e8-892f-7004-9f5d-a76527a7fcc9"
    second_id = "d7bfe956-b315-4049-845d-ad4a6f9bfd28"
    name = "\U0001f4d6Story Mode \u270d\U0001f3fb"
    raw = {
        "prompts": [
            {"identifier": first_id, "name": name,
             "content": "First story mode instructions.", "role": "system"},
            {"identifier": second_id, "name": name,
             "content": "Different story mode instructions.", "role": "assistant",
             "injection_position": 1, "injection_depth": 2, "injection_order": 42},
        ],
        "prompt_order": [{"order": [
            {"identifier": first_id, "enabled": False},
            {"identifier": second_id, "enabled": False},
        ]}],
    }
    original = deepcopy(raw)
    importer = SillyTavernImporter()

    result = importer.import_preset(raw)
    blocks = result["blocks"]

    assert [block["id"] for block in blocks] == ["st_story_mode", "st_story_mode_2"]
    assert [block["display_name"] for block in blocks] == [name, name]
    assert [block["config"]["text"] for block in blocks] == [
        "First story mode instructions.", "Different story mode instructions.",
    ]
    assert [block["enabled"] for block in blocks] == [False, False]
    assert blocks[1]["role_type"] == "assistant"
    assert blocks[1]["placement"] == "chat_injection"
    assert blocks[1]["depth"] == 2
    assert blocks[1]["order"] == 42
    assert result["stats"] == {"total": 2, "imported": 2, "skipped": 0, "skipped_ids": []}
    assert len(PromptCompiler().normalize_pipeline(blocks)) == 2
    assert importer.import_preset(raw) == result
    assert raw == original


def test_st_import_disambiguates_sanitized_ids_and_reserves_natural_suffixes():
    from backend.engine.st_importer import SillyTavernImporter

    identifiers = ["Story-A", "story_a", "story_a_2", "STORY_A", "story_a_3"]
    raw = {"prompts": [
        {"identifier": identifier, "name": f"Prompt {index}",
         "content": f"Instructions {index}.", "enabled": index % 2 == 0}
        for index, identifier in enumerate(identifiers)
    ]}
    importer = SillyTavernImporter()

    blocks = importer.import_preset(raw)["blocks"]

    assert [block["id"] for block in blocks] == [
        "story_a", "story_a_4", "story_a_2", "story_a_5", "story_a_3",
    ]
    assert [block["config"]["text"] for block in blocks] == [
        f"Instructions {index}." for index in range(len(identifiers))
    ]
    assert [block["enabled"] for block in blocks] == [True, False, True, False, True]
    assert len(PromptCompiler().normalize_pipeline(blocks)) == len(identifiers)
    assert importer.import_preset(raw)["blocks"] == blocks


def test_st_import_skipped_prompts_do_not_reserve_ids():
    from backend.engine.st_importer import SillyTavernImporter

    result = SillyTavernImporter().import_preset({"prompts": [
        {"identifier": "Story-A", "content": "First."},
        {"identifier": "story_a", "content": "Second."},
        {"identifier": "story_a_2", "content": "{{// Empty placeholder}}"},
    ]})

    assert [block["id"] for block in result["blocks"]] == ["story_a", "story_a_2"]
    assert result["stats"]["imported"] == 2
    assert result["stats"]["skipped"] == 1


def test_command_messages_stay_out_of_the_prompt():
    # Slash-command exchanges live in the transcript for the player but must
    # never reach the storyteller LLM.
    compiler = PromptCompiler()
    state = {
        "input_text": "I open the iron door.",
        "chat_messages": [
            {"role": "user", "content": "I walk into the tavern.", "meta": {"ts": "t"}},
            {"role": "user", "content": "/plot", "meta": {"ts": "t", "command": True}},
            {"role": "system", "content": "[Plot] Act 1 of 3.", "meta": {"ts": "t", "command": True}},
        ],
    }

    compiled = compiler.compile(state)
    contents = [message["content"] for message in compiled["messages"]]

    assert "I walk into the tavern." in contents
    assert "/plot" not in contents
    assert "[Plot] Act 1 of 3." not in contents
    print("Command message exclusion test passed.")


def test_story_style_injected_at_depth_zero():
    # The save's editable themes/tags/pacing must land as the final system
    # directive of every turn, after the player's input.
    compiler = PromptCompiler()
    state = {
        "input_text": "I order a drink.",
        "chat_messages": [
            {"role": "user", "content": "I walk into the tavern."},
            {"role": "ai", "content": "The barkeep glares at you."},
        ],
        "story_style": {"themes": "redemption, found family", "tags": "dark fantasy", "pacing": "slow burn"},
    }

    compiled = compiler.compile(state)
    messages = compiled["messages"]

    assert messages[-1]["role"] == "system"
    assert "<story_style>" in messages[-1]["content"]
    assert "Themes: redemption, found family" in messages[-1]["content"]
    assert "Tags: dark fantasy" in messages[-1]["content"]
    assert "Pacing: slow burn" in messages[-1]["content"]
    assert messages[-2] == {"role": "user", "content": "I order a drink."}
    assert any(entry["id"] == "engine_story_style" for entry in compiled["trace"])
    print("Story style depth-0 injection test passed.")


def test_empty_story_style_injects_nothing():
    compiler = PromptCompiler()
    state = {
        "input_text": "I order a drink.",
        "chat_messages": [],
        "story_style": {"themes": "  ", "tags": "", "pacing": ""},
    }

    compiled = compiler.compile(state)

    assert all("<story_style>" not in m["content"] for m in compiled["messages"])
    assert compiled["messages"][-1] == {"role": "user", "content": "I order a drink."}

    # Partially filled: only the set fields are rendered.
    text = render_story_style({"themes": "", "tags": "", "pacing": "breakneck"})
    assert "Pacing: breakneck" in text
    assert "Themes:" not in text and "Tags:" not in text
    print("Empty story style no-op test passed.")


def test_invalid_pipeline_rejected():
    compiler = PromptCompiler()
    try:
        compiler.normalize_pipeline([
            {
                "id": "bad",
                "type": "unknown",
                "role_type": "system",
                "placement": "system_relative",
                "config": {},
            }
        ])
    except PromptPipelineValidationError:
        print("Invalid prompt pipeline rejection test passed.")
        return

    raise AssertionError("Invalid prompt pipeline was not rejected.")


async def _graph_records_prompt_trace():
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
                await _assert_prompt_trace(engine)
            finally:
                # Windows: the open SQLite handle would make the temp dir
                # cleanup fail with PermissionError.
                engine.close_memory()
    finally:
        if previous_mode is None:
            os.environ.pop("LLM_MODE", None)
        else:
            os.environ["LLM_MODE"] = previous_mode


async def _assert_prompt_trace(engine):
    result = await engine.app.ainvoke({
        "active_save_id": "prompt_test",
        "input_text": "I test the compiler.",
        "module_data": {"wb_core_rpg": {"hp": 85}},
        "module_configs": {"wb_core_rpg": {"progression_system": "xp"}},
        "characters": {},
        "current_context": [],
        "history": [],
        "chat_messages": [],
        "turn": 0,
    })

    assert result["history"][-1].startswith("Mock outcome: I test the compiler.")

    trace = result["last_prompt_trace"]
    trace_ids = [entry["id"] for entry in trace]
    # Core engine blocks and the RPG module blocks must appear in this
    # order; other loaded modules may contribute additional entries.
    expected_order = [
        "core_narrator_rules",
        "world_rules_context",
        "player_character_context",
        "engine_context",
        "storyteller_task",
        "wb_core_rpg:character_sheet",
        "wb_core_rpg:action_feasibility",
    ]
    positions = [trace_ids.index(block_id) for block_id in expected_order]
    assert positions == sorted(positions), f"Trace order mismatch: {trace_ids}"

    by_id = {entry["id"]: entry for entry in trace}
    assert not by_id["wb_core_rpg:character_sheet"]["skipped"]
    # In mock mode the LLM returns non-JSON, so the action assessment
    # stays empty and the feasibility block renders no content.
    assert by_id["wb_core_rpg:action_feasibility"]["skipped"]
    print("Graph prompt trace test passed.")


def test_graph_records_prompt_trace():
    asyncio.run(_graph_records_prompt_trace())


async def _graph_prompt_preview_includes_messages_and_module_blocks():
    base_dir = os.path.dirname(os.path.abspath(__file__))
    registry = ModuleRegistry(os.path.join(base_dir, "modules"))
    registry.load_all_modules()
    engine = EngineGraph(registry)

    preview = await engine.compile_prompt_preview(
        {
            "active_save_id": "preview_test",
            "input_text": "I preview the prompt.",
            "module_data": {"wb_core_rpg": {"hp": 42, "action_assessment": {
                "feasibility": 7,
                "skill_used": "sword_stance",
                "difficulty": "moderate",
                "failure_reason": "",
            }}},
            "module_configs": {"wb_core_rpg": {"progression_system": "xp"}},
            "characters": {},
            "current_context": ["<scene>A stone hallway.</scene>"],
            "history": [],
            "chat_messages": [],
            "turn": 0,
        },
        [
            {
                "id": "preview_rules",
                "type": "static_text",
                "source": "user",
                "enabled": True,
                "role_type": "system",
                "placement": "system_relative",
                "depth": None,
                "config": {"text": "Preview this prompt exactly."},
            }
        ],
    )

    contents = [message["content"] for message in preview["messages"]]
    trace_ids = [entry["id"] for entry in preview["trace"]]

    assert contents[0] == "Preview this prompt exactly."
    assert "I preview the prompt." in contents
    # The seeded action assessment must render through the feasibility block.
    assert any("Ruling:" in content for content in contents)
    assert "preview_rules" in trace_ids
    assert "wb_core_rpg:character_sheet" in trace_ids
    assert "wb_core_rpg:action_feasibility" in trace_ids
    print("Graph prompt preview test passed.")




def test_auto_player_action_prompt():
    state = {
        "characters": {"default_player": {
            "name": "Nyx",
            "race": "Half-elf",
            "personality": "Reckless, loyal, allergic to authority.",
        }},
        "history": [
            "You crest the ridge at dusk.",
            "The bandit camp sprawls below, fires guttering in the wind.",
        ],
    }

    prompt = build_auto_player_action_prompt(state, nudge="have her sneak toward the camp")
    assert "Nyx" in prompt
    assert "Reckless, loyal, allergic to authority." in prompt
    assert "The bandit camp sprawls below" in prompt
    assert "have her sneak toward the camp" in prompt
    assert "first person" in prompt
    # The generator declares attempts; outcomes belong to the storyteller.
    assert "never its" in prompt and "outcome" in prompt

    # Without a nudge the direction line is absent entirely.
    no_nudge = build_auto_player_action_prompt(state)
    assert "Direction from the player" not in no_nudge

    # Degrades gracefully with no character or story yet.
    bare = build_auto_player_action_prompt({})
    assert "the protagonist" in bare
    print("Auto player action prompt test passed.")


def test_auto_player_action_generation_mock():
    async def run():
        previous_mode = os.environ.get("LLM_MODE")
        os.environ["LLM_MODE"] = "mock"
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            registry = ModuleRegistry(os.path.join(base_dir, "modules"))
            registry.load_all_modules()
            engine = EngineGraph(registry)
            action = await engine.generate_auto_player_action(
                {"characters": {"default_player": {"name": "Nyx"}}, "history": []},
                nudge="scout ahead",
            )
            # Mock bridge answers with a canned string; the engine passes it
            # through cleaned of stray whitespace.
            assert action.startswith("[mock llm response")
        finally:
            if previous_mode is None:
                os.environ.pop("LLM_MODE", None)
            else:
                os.environ["LLM_MODE"] = previous_mode

    asyncio.run(run())
    print("Auto player action mock generation test passed.")


async def run_all_tests():
    test_default_pipeline_compiles_messages()
    test_chat_injection_depth_and_veto_order()
    test_same_depth_injections_follow_insertion_order()
    test_injection_depth_counts_chat_messages_not_other_injections()
    test_invalid_injection_order_rejected()
    test_st_import_carries_injection_order()
    test_chat_history_block_limits_turns()
    test_disabled_chat_history_block_omits_transcript()
    test_pipeline_without_chat_history_block_keeps_legacy_order()
    test_chat_history_block_position_moves_transcript()
    test_chat_history_block_validation()
    test_auto_player_action_prompt()
    test_auto_player_action_generation_mock()
    test_invalid_pipeline_rejected()
    await _graph_records_prompt_trace()
    await _graph_prompt_preview_includes_messages_and_module_blocks()


def test_graph_prompt_preview_includes_messages_and_module_blocks():
    asyncio.run(_graph_prompt_preview_includes_messages_and_module_blocks())


if __name__ == "__main__":
    asyncio.run(run_all_tests())


def test_module_block_anchoring_in_pipeline():
    compiler = PromptCompiler()

    def _anchor():
        return {
            "id": "wb_x:threads", "type": "module_prompt", "source": "module:wb_x",
            "enabled": True, "role_type": "system", "placement": "system_relative",
            "depth": None, "config": {},
        }

    rules = {
        "id": "rules", "type": "static_text", "source": "user", "enabled": True,
        "role_type": "system", "placement": "system_relative", "depth": None,
        "config": {"text": "Narrate tersely."},
    }
    module_blocks = [{
        "id": "wb_x:threads", "type": "module_prompt", "source": "module:wb_x",
        "enabled": True, "role_type": "system", "placement": "system_relative",
        "depth": None, "config": {"text": "Thread guidance."},
    }]
    state = {"input_text": "hi", "chat_messages": []}

    # Anchored: the module's rendered content lands at the anchor's position
    # (ahead of "rules"), exactly once -- not appended after the pipeline.
    compiled = compiler.compile(state, [_anchor(), rules], module_blocks=module_blocks)
    contents = [m["content"] for m in compiled["messages"]]
    assert contents[0] == "Thread guidance."
    assert contents[1] == "Narrate tersely."
    assert contents.count("Thread guidance.") == 1

    # Module inactive (no module blocks this compile): the anchor is skipped
    # with a clear trace reason instead of erroring or rendering stale text.
    compiled = compiler.compile(state, [_anchor(), rules])
    assert all("Thread guidance." not in m["content"] for m in compiled["messages"])
    entry = next(e for e in compiled["trace"] if e["id"] == "wb_x:threads")
    assert entry["skipped"] is True
    assert "module" in entry["reason"]

    # A disabled anchor suppresses the module block entirely (it was consumed
    # by the anchor, so it must not fall back to the appended position).
    disabled = _anchor()
    disabled["enabled"] = False
    compiled = compiler.compile(state, [disabled, rules], module_blocks=module_blocks)
    assert all("Thread guidance." not in m["content"] for m in compiled["messages"])

    # Unanchored module blocks keep the historical append behavior.
    compiled = compiler.compile(state, [rules], module_blocks=module_blocks)
    contents = [m["content"] for m in compiled["messages"]]
    assert "Thread guidance." in contents

    # A module-sourced block carrying its own static text still renders as-is
    # (it is not mistaken for an empty anchor).
    legacy = {
        "id": "combat_note", "type": "module_prompt", "source": "module:wb_y",
        "enabled": True, "role_type": "system", "placement": "system_relative",
        "depth": None, "config": {"text": "Baked-in module text."},
    }
    compiled = compiler.compile(state, [legacy, rules])
    assert any("Baked-in module text." in m["content"] for m in compiled["messages"])
    print("Module block anchoring test passed.")


def test_continue_prompt_in_world_grounding_st_macros_and_nonempty_fallback():
    compiler = PromptCompiler()

    # Default continue prompt resolves ${player_name} (and handles explicit None/empty names).
    state = {
        "input_text": "   ",
        "characters": {"default_player": {"name": "Seraphina"}},
        "chat_messages": [{"role": "ai", "content": "Rain lashes the cobblestones."}],
    }
    compiled = compiler.compile(state)
    user_msg = compiled["messages"][-1]
    assert user_msg["role"] == "user"
    assert "Seraphina" in user_msg["content"]
    assert "${player_name}" not in user_msg["content"]

    null_name_state = {
        "input_text": "",
        "characters": {"default_player": {"name": None}},
        "chat_messages": [],
    }
    assert "Adventurer" in compiler.compile(null_name_state)["messages"][-1]["content"]

    # Continue prompt supports SillyTavern macros ({{user}}, {{getvar::...}}, {{trim}})
    # without re-parsing literal {{...}} inside player data.
    preset_pipeline = [
        {
            "id": "st_vars",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Rules.{{setvar::beat::next scene beat}}", "st_macros": True},
        },
        {
            "id": "chat_history",
            "type": "chat_history",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"max_turns": None},
        },
    ]
    st_state = {
        "input_text": "",
        "characters": {"default_player": {"name": "Nyx {{roll:1d20}}"}},
        "continue_prompt": "Advance the {{getvar::beat}} around {{user}}.{{trim}}",
        "chat_messages": [{"role": "ai", "content": "The torch flickers."}],
    }
    st_compiled = compiler.compile(st_state, preset_pipeline)
    assert st_compiled["messages"][-1] == {
        "role": "user",
        "content": "Advance the next scene beat around Nyx {{roll:1d20}}.",
    }

    # Custom continue prompts that resolve to whitespace/empty (e.g. {{noop}} or comments)
    # fall back to the grounded default rather than emitting an empty user message.
    empty_macro_state = {
        "input_text": "",
        "characters": {"default_player": {"name": "Kael"}},
        "continue_prompt": "{{noop}}   {{// empty comment }}",
        "chat_messages": [{"role": "ai", "content": "Silence settles over the crypt."}],
    }
    fallback_msg = compiler.compile(empty_macro_state)["messages"][-1]
    assert fallback_msg["role"] == "user"
    assert fallback_msg["content"] == compiler.resolve_macros(DEFAULT_CONTINUE_PROMPT, empty_macro_state)
    assert fallback_msg["content"].strip() != ""


def test_strict_post_processing_normalizes_roles_prefills_and_trace():
    compiler = PromptCompiler()

    pipeline = [
        {
            "id": "sys_1",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "System rule A."},
        },
        {
            "id": "sys_2",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "System rule B."},
        },
        {
            "id": "chat_history",
            "type": "chat_history",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"max_turns": None},
        },
        {
            "id": "post_history_sys",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "config": {"text": "Post-history writer directive."},
        },
        {
            "id": "assistant_prefill",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "assistant",
            "placement": "chat_injection",
            "depth": 0,
            "order": 999,
            "config": {"text": "Understood, continuing dark narration:"},
        },
    ]

    # Turn 0 opening AI intro + consecutive AI continue turns + story_style + lore @ depth 0 + veto.
    state = {
        "input_text": "",
        "characters": {"default_player": {"name": "Vesper"}},
        "story_style": {"themes": "Gothic horror", "pacing": "Slow burn"},
        "lore_depth_injections": [{"depth": 0, "text": "<lorebook>\n- Blood moon rises.\n</lorebook>"}],
        "chat_messages": [
            {"role": "ai", "content": "Opening scene in the cathedral."},
            {"role": "ai", "content": "A bell tolls in the fog."},
        ],
    }

    # Legacy default (strict_post_processing=False) stays unchanged: trailing depth-0 blocks
    # and assistant prefill remain separate messages after the continue prompt.
    legacy = compiler.compile(state, pipeline, validation_veto="Do not invent stats.")
    assert legacy["messages"][-1]["role"] == "assistant"
    assert [m["role"] for m in legacy["messages"]].count("system") > 1

    # Strict post-processing normalizes the entire message array for Argon / Opus 5.5.
    strict = compiler.compile(
        state,
        pipeline,
        validation_veto="Do not invent stats.",
        strict_post_processing=True,
    )
    msgs = strict["messages"]
    roles = [m["role"] for m in msgs]

    # Exactly one leading system message, then strict user <-> assistant alternation ending on user.
    assert roles == ["system", "user", "assistant", "user"]
    assert msgs[0]["content"] == "System rule A.\n\nSystem rule B."
    assert msgs[1]["content"] == "Begin the story."
    # Consecutive assistant turns from intro + prior continue are merged cleanly.
    assert msgs[2]["content"] == "Opening scene in the cathedral.\n\nA bell tolls in the fog."
    # Post-history system block, continue prompt, lore @ depth 0, story_style, and validation veto
    # all merge into the final non-empty user message, while assistant prefill is skipped.
    final_user = msgs[3]["content"]
    assert "Post-history writer directive." in final_user
    assert "Vesper" in final_user
    assert "Blood moon rises." in final_user
    assert "<story_style>" in final_user
    assert "Do not invent stats." in final_user
    assert all("Understood, continuing dark narration:" not in m["content"] for m in msgs)

    trace_by_id = {entry["id"]: entry for entry in strict["trace"]}
    assert trace_by_id["assistant_prefill"]["skipped"] is True
    assert "strict post-processing" in trace_by_id["assistant_prefill"]["reason"]
    assert trace_by_id["sys_1"]["message_index"] == 0
    assert trace_by_id["sys_2"]["message_index"] == 0
    assert trace_by_id["chat_history"]["message_index"] == 2
    assert trace_by_id["post_history_sys"]["message_index"] == 3
    assert trace_by_id["engine_story_style"]["message_index"] == 3
    assert trace_by_id["engine_validation_veto"]["message_index"] == 3


def test_engine_graph_strict_post_processing_setting_applies_to_preview_and_storyteller():
    async def run():
        previous_mode = os.environ.get("LLM_MODE")
        os.environ["LLM_MODE"] = "mock"
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            registry = ModuleRegistry(os.path.join(base_dir, "modules"))
            registry.load_all_modules()
            engine = EngineGraph(registry)
            assert engine.settings.get("prompt.strict_post_processing") is False

            state = {
                "active_save_id": "strict_test",
                "input_text": "",
                "story_style": {"themes": "Dark fantasy"},
                "module_data": {"wb_core_rpg": {"hp": 20, "action_assessment": {
                    "feasibility": 8,
                    "skill_used": "stealth",
                    "difficulty": "easy",
                    "failure_reason": "",
                }}},
                "module_configs": {"wb_core_rpg": {"progression_system": "xp"}},
                "characters": {"default_player": {"name": "Corvus"}},
                "current_context": ["<scene>Crypt entrance.</scene>"],
                "history": ["The iron gate groans."],
                "chat_messages": [{"role": "ai", "content": "The iron gate groans."}],
                "turn": 1,
            }

            # Off by default: trailing depth-0 system blocks (<story_style>, feasibility) end as system.
            preview_off = await engine.compile_prompt_preview(state, state.get("prompt_pipeline"))
            assert preview_off["messages"][-1]["role"] == "system"

            # Turned on globally: preview and storyteller both normalize to strict alternation ending on user.
            await engine.settings.update({"prompt.strict_post_processing": True}, scope="global")
            assert engine.settings.get("prompt.strict_post_processing") is True
            preview_on = await engine.compile_prompt_preview(state, state.get("prompt_pipeline"))
            roles = [m["role"] for m in preview_on["messages"]]
            assert roles[0] == "system"
            assert roles[-1] == "user"
            assert "system" not in roles[1:]
            for a, b in zip(roles[1:], roles[2:]):
                assert a != b

            captured = {}

            async def fake_generate(messages, **kwargs):
                captured["messages"] = messages
                return {"content": "Shadows stir beyond the gate.", "reasoning": "", "model": "mock", "usage": {}}

            engine.llm.generate_story_from_messages = fake_generate
            out = await engine.storyteller_node(state)
            sent_roles = [m["role"] for m in captured["messages"]]
            assert sent_roles == roles
            assert sent_roles[-1] == "user"
            assert out["last_prompt_trace"][-1]["message_index"] == len(captured["messages"]) - 1
        finally:
            if previous_mode is None:
                os.environ.pop("LLM_MODE", None)
            else:
                os.environ["LLM_MODE"] = previous_mode

    asyncio.run(run())


def test_fold_user_input_into_last_assistant_message():
    compiler = PromptCompiler()
    state = {
        "input_text": "I denounce the council's decree in the square.",
        "characters": {"default_player": {"name": "Maren"}},
        "story_style": {"themes": "Political intrigue"},
        "chat_messages": [
            {"role": "ai", "content": "The banner hangs over the courtyard."},
            {"role": "user", "content": "I step onto the stone plinth."},
            {"role": "ai", "content": "The crowd falls silent and turns to watch."},
        ],
    }

    # Off by default: latest user input stays in the final user message.
    normal = compiler.compile(state)
    assert any(
        m["role"] == "user" and m["content"] == "I denounce the council's decree in the square."
        for m in normal["messages"]
    )

    # Enabled: latest user input is appended (clearly labeled) to the last assistant output,
    # and the final user turn carries only the neutral continuation cue.
    folded = compiler.compile(state, fold_user_input=True)
    msgs = folded["messages"]
    assistant_msgs = [m for m in msgs if m["role"] == "assistant"]
    user_msgs = [m for m in msgs if m["role"] == "user"]

    assert assistant_msgs[-1]["content"] == (
        "The crowd falls silent and turns to watch.\n\n"
        "[User message]\n"
        "I denounce the council's decree in the square."
    )
    assert user_msgs[-1]["content"] == FOLDED_USER_INPUT_CONTINUE_PROMPT
    assert "denounce" not in user_msgs[-1]["content"]
    # Prior saved chat messages must not be mutated.
    assert state["chat_messages"][-1]["content"] == "The crowd falls silent and turns to watch."

    # Works cleanly alongside strict_post_processing=True (raw user text stays in assistant,
    # while trailing depth-0 directives merge into the neutral continuation user turn).
    strict_folded = compiler.compile(state, fold_user_input=True, strict_post_processing=True)
    s_msgs = strict_folded["messages"]
    assert s_msgs[-1]["role"] == "user"
    assert FOLDED_USER_INPUT_CONTINUE_PROMPT in s_msgs[-1]["content"]
    assert "<story_style>" in s_msgs[-1]["content"]
    assert "denounce" not in s_msgs[-1]["content"]
    assert s_msgs[-2]["role"] == "assistant"
    assert "[User message]\nI denounce the council's decree in the square." in s_msgs[-2]["content"]


def test_fold_user_input_skips_continue_turns_and_user_message_override():
    compiler = PromptCompiler()
    base_state = {
        "input_text": "",
        "characters": {"default_player": {"name": "Maren"}},
        "chat_messages": [
            {"role": "ai", "content": "The rain taps against the shutters."},
        ],
    }

    # Empty-input continue turn: nothing folded into assistant; normal continue prompt used.
    cont = compiler.compile(base_state, fold_user_input=True)
    assistant_msgs = [m for m in cont["messages"] if m["role"] == "assistant"]
    user_msgs = [m for m in cont["messages"] if m["role"] == "user"]
    assert assistant_msgs[-1]["content"] == "The rain taps against the shutters."
    assert "[User message]" not in assistant_msgs[-1]["content"]
    assert user_msgs[-1]["content"] == compiler.resolve_macros(DEFAULT_CONTINUE_PROMPT, base_state)

    # Opening scene / explicit user_message_override: never folded.
    opening = compiler.compile(
        {**base_state, "input_text": "Ignored when override is set"},
        fold_user_input=True,
        user_message_override="Begin the story.",
    )
    opening_assistants = [m for m in opening["messages"] if m["role"] == "assistant"]
    opening_users = [m for m in opening["messages"] if m["role"] == "user"]
    assert opening_assistants[-1]["content"] == "The rain taps against the shutters."
    assert opening_users[-1]["content"] == "Begin the story."


def test_cache_dynamic_state_bottom_keeps_prefix_identical_across_turns():
    compiler = PromptCompiler()
    pipeline = [
        {
            "id": "core_rules",
            "type": "static_text",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Core Rules",
            "category": "system_prompt",
            "generation_types": None,
            "config": {"text": "Static narrator rules."},
        },
        {
            "id": "engine_context",
            "type": "engine_context",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Engine Context",
            "category": "utility",
            "generation_types": None,
            "config": {"empty_text": ""},
        },
        {
            "id": "chat_history",
            "type": "chat_history",
            "source": "engine",
            "enabled": True,
            "role_type": "system",
            "placement": "system_relative",
            "depth": None,
            "display_name": "Chat History",
            "category": "utility",
            "generation_types": None,
            "config": {"max_turns": None},
        },
        {
            "id": "bolt_cot",
            "type": "static_text",
            "source": "user",
            "enabled": True,
            "role_type": "user",
            "placement": "chat_injection",
            "depth": 0,
            "display_name": "BOLT CoT",
            "category": "utility",
            "generation_types": None,
            "config": {"text": "Think carefully before replying."},
        },
    ]

    def make_module_blocks(time_str: str, hp: int):
        return [
            {
                "id": "wb_time_tracker:time_context",
                "type": "module_prompt",
                "source": "module:wb_time_tracker",
                "enabled": True,
                "role_type": "system",
                "placement": "system_relative",
                "depth": None,
                "config": {"text": f"<time>{time_str}</time>"},
            },
            {
                "id": "wb_core_rpg:character_sheet",
                "type": "module_prompt",
                "source": "module:wb_core_rpg",
                "enabled": True,
                "role_type": "system",
                "placement": "system_relative",
                "depth": None,
                "config": {"text": f"<rpg>HP: {hp}/20</rpg>"},
            },
            {
                "id": "wb_plot_director:plot_thread",
                "type": "module_prompt",
                "source": "module:wb_plot_director",
                "enabled": True,
                "role_type": "system",
                "placement": "chat_injection",
                "depth": 0,
                "config": {"text": "<plot>Find the silver key.</plot>"},
            },
        ]

    turn1_state = {
        "input_text": "I open the tavern door.",
        "current_context": ["<memory>Met the blacksmith.</memory>"],
        "story_style": {"themes": "Mystery"},
        "chat_messages": [
            {"role": "user", "content": "I arrive in the village."},
            {"role": "ai", "content": "Rain pelts the cobblestones."},
        ],
    }

    # Off by default: engine_context sits before chat_history.
    off_res = compiler.compile(turn1_state, pipeline, module_blocks=make_module_blocks("09:00", 20))
    off_trace = {e["id"]: e for e in off_res["trace"]}
    assert off_trace["engine_context"]["message_index"] < off_trace["chat_history"]["message_index"]

    # Turn 1 with beta toggle ON: static rules -> chat_history -> user input -> dynamic state -> depth-0 directives.
    t1 = compiler.compile(
        turn1_state,
        pipeline,
        module_blocks=make_module_blocks("09:00", 20),
        cache_dynamic_state_bottom=True,
    )
    t1_trace = {e["id"]: e for e in t1["trace"]}
    assert t1_trace["core_rules"]["message_index"] == 0
    assert t1_trace["chat_history"]["message_index"] == 1
    assert t1_trace["engine_context"]["placement"] == "chat_injection"
    assert t1_trace["engine_context"]["depth"] == 0
    assert t1_trace["engine_context"]["message_index"] > t1_trace["chat_history"]["message_index"]
    assert t1_trace["wb_time_tracker:time_context"]["message_index"] > t1_trace["chat_history"]["message_index"]
    assert t1_trace["wb_core_rpg:character_sheet"]["message_index"] > t1_trace["chat_history"]["message_index"]
    # Dynamic state lands before standard depth-0 directives (BOLT CoT, plot_thread, story_style).
    assert t1_trace["engine_context"]["message_index"] < t1_trace["bolt_cot"]["message_index"]
    assert t1_trace["wb_core_rpg:character_sheet"]["message_index"] < t1_trace["bolt_cot"]["message_index"]

    # Turn 2: RAG memories, clock, and HP all change, and Turn 1 is appended to chat_history.
    turn2_state = {
        "input_text": "I order an ale.",
        "current_context": ["<memory>The innkeeper eyes your sword.</memory>"],
        "story_style": {"themes": "Mystery"},
        "chat_messages": [
            {"role": "user", "content": "I arrive in the village."},
            {"role": "ai", "content": "Rain pelts the cobblestones."},
            {"role": "user", "content": "I open the tavern door."},
            {"role": "ai", "content": "Warm hearthlight spills across the floor."},
        ],
    }
    t2 = compiler.compile(
        turn2_state,
        pipeline,
        module_blocks=make_module_blocks("09:15", 17),
        cache_dynamic_state_bottom=True,
    )

    # Everything up to and including Turn 1's user message (indices 0..3) is byte-identical!
    assert t1["messages"][:4] == t2["messages"][:4]
    assert t1["messages"][3] == {"role": "user", "content": "I open the tavern door."}

    # Also verify prefix stability when combined with strict_post_processing=True.
    t1_strict = compiler.compile(
        turn1_state,
        pipeline,
        module_blocks=make_module_blocks("09:00", 20),
        strict_post_processing=True,
        cache_dynamic_state_bottom=True,
    )
    t2_strict = compiler.compile(
        turn2_state,
        pipeline,
        module_blocks=make_module_blocks("09:15", 17),
        strict_post_processing=True,
        cache_dynamic_state_bottom=True,
    )
    # System message + all prior chat_history turns (indices 0..2) stay byte-identical!
    assert t1_strict["messages"][:3] == t2_strict["messages"][:3]
    assert t2_strict["messages"][-1]["role"] == "user"
    assert "<time>09:15</time>" in t2_strict["messages"][-1]["content"]
    assert "<rpg>HP: 17/20</rpg>" in t2_strict["messages"][-1]["content"]


def test_engine_graph_fold_user_input_setting_applies_to_preview_and_storyteller():
    async def run():
        previous_mode = os.environ.get("LLM_MODE")
        os.environ["LLM_MODE"] = "mock"
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            registry = ModuleRegistry(os.path.join(base_dir, "modules"))
            registry.load_all_modules()
            engine = EngineGraph(registry)
            assert engine.settings.get("prompt.fold_user_input_into_assistant") is False

            state = {
                "active_save_id": "fold_test",
                "input_text": "I question the magistrate about the missing ledger.",
                "characters": {"default_player": {"name": "Corvus"}},
                "current_context": ["<scene>Hall of records.</scene>"],
                "history": ["The magistrate shuts the ledger with a snap."],
                "chat_messages": [{"role": "ai", "content": "The magistrate shuts the ledger with a snap."}],
                "turn": 1,
            }

            # Off by default: input stays in the user message.
            preview_off = await engine.compile_prompt_preview(state, state.get("prompt_pipeline"))
            assert any(
                m["role"] == "user" and m["content"] == state["input_text"]
                for m in preview_off["messages"]
            )

            # Turned on globally: preview and storyteller both fold input into the last assistant message.
            await engine.settings.update({"prompt.fold_user_input_into_assistant": True}, scope="global")
            assert engine.settings.get("prompt.fold_user_input_into_assistant") is True

            preview_on = await engine.compile_prompt_preview(state, state.get("prompt_pipeline"))
            preview_assistants = [m for m in preview_on["messages"] if m["role"] == "assistant"]
            preview_users = [m for m in preview_on["messages"] if m["role"] == "user"]
            assert preview_assistants[-1]["content"].endswith(
                "[User message]\nI question the magistrate about the missing ledger."
            )
            assert preview_users[-1]["content"] == FOLDED_USER_INPUT_CONTINUE_PROMPT

            captured = {}

            async def fake_generate(messages, **kwargs):
                captured["messages"] = messages
                return {"content": "The magistrate's jaw tightens.", "reasoning": "", "model": "mock", "usage": {}}

            engine.llm.generate_story_from_messages = fake_generate
            await engine.storyteller_node(state)
            sent_assistants = [m for m in captured["messages"] if m["role"] == "assistant"]
            sent_users = [m for m in captured["messages"] if m["role"] == "user"]
            assert sent_assistants[-1]["content"] == preview_assistants[-1]["content"]
            assert sent_users[-1]["content"] == FOLDED_USER_INPUT_CONTINUE_PROMPT
            assert state["chat_messages"][-1]["content"] == "The magistrate shuts the ledger with a snap."
        finally:
            if previous_mode is None:
                os.environ.pop("LLM_MODE", None)
            else:
                os.environ["LLM_MODE"] = previous_mode

    asyncio.run(run())


def test_engine_graph_cache_dynamic_state_bottom_setting_defaults_off_and_applies():
    async def run():
        previous_mode = os.environ.get("LLM_MODE")
        os.environ["LLM_MODE"] = "mock"
        try:
            base_dir = os.path.dirname(os.path.abspath(__file__))
            registry = ModuleRegistry(os.path.join(base_dir, "modules"))
            registry.load_all_modules()
            engine = EngineGraph(registry)
            assert engine.settings.get("prompt.cache_dynamic_state_bottom") is False

            state = {
                "active_save_id": "cache_bottom_test",
                "input_text": "I step inside.",
                "module_data": {
                    "wb_time_tracker": {"day": 1, "hour": 10, "minute": 30},
                    "wb_core_rpg": {"hp": 18, "max_hp": 20},
                },
                "module_configs": {"wb_core_rpg": {"progression_system": "xp"}},
                "characters": {"default_player": {"name": "Corvus"}},
                "current_context": ["<scene>Dusty library.</scene>"],
                "history": ["The heavy oak door creaks open."],
                "chat_messages": [{"role": "ai", "content": "The heavy oak door creaks open."}],
                "turn": 1,
            }

            preview_off = await engine.compile_prompt_preview(state, state.get("prompt_pipeline"))
            off_trace = {e["id"]: e for e in preview_off["trace"]}
            assert off_trace["engine_context"]["message_index"] < off_trace["chat_history"]["message_index"]

            await engine.settings.update({"prompt.cache_dynamic_state_bottom": True}, scope="global")
            assert engine.settings.get("prompt.cache_dynamic_state_bottom") is True
            preview_on = await engine.compile_prompt_preview(state, state.get("prompt_pipeline"))
            on_trace = {e["id"]: e for e in preview_on["trace"]}
            assert on_trace["engine_context"]["message_index"] > on_trace["chat_history"]["message_index"]
            assert on_trace["engine_context"]["placement"] == "chat_injection"
            assert on_trace["engine_context"]["depth"] == 0
        finally:
            if previous_mode is None:
                os.environ.pop("LLM_MODE", None)
            else:
                os.environ["LLM_MODE"] = previous_mode

    asyncio.run(run())

