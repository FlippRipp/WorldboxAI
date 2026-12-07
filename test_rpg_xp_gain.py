import asyncio
import importlib.util
from pathlib import Path


def _load_backend():
    path = Path(__file__).parent / "modules" / "wb_core_rpg" / "backend.py"
    spec = importlib.util.spec_from_file_location("wb_core_rpg_backend", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _state(config=None, char=None):
    return {
        "module_configs": {"wb_core_rpg": config or {}},
        "module_data": {"wb_core_rpg": char or {}},
    }


def _char(**overrides):
    base = {
        "stats": {s: 10 for s in ["power", "agility", "vitality", "intelligence", "spirit", "charm"]},
        "skills": {},
        "level": 1,
        "xp": 0,
        "hp": 85,
        "max_hp": 85,
    }
    base.update(overrides)
    return base


def _run(backend, mutation, config, char):
    return asyncio.run(backend.on_mutate_state(mutation, _state(config, char), None))


def test_successful_action_awards_scaled_xp():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    result = _run(backend, {}, {"xp_gain_condition": "successful_action", "xp_per_action": 10}, char)
    # hard weight = 1.75 -> 18 XP
    assert result["module_data"]["wb_core_rpg"]["xp"] == 18


def test_default_condition_defers_to_post_turn_judge():
    # No xp_gain_condition set: the default is the LLM judge, which rules in a
    # dedicated post-turn call — the mutate phase itself awards nothing.
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 7, "difficulty": "moderate"})
    result = _run(backend, {}, {"xp_per_action": 10}, char)
    assert result == {}


def test_failed_action_grants_no_xp_when_success_required():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 1, "difficulty": "impossible"})
    result = _run(backend, {}, {"xp_gain_condition": "successful_action"}, char)
    assert result == {}


def test_any_action_rewards_a_failed_attempt():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 2, "difficulty": "hard"})
    result = _run(backend, {}, {"xp_gain_condition": "any_action", "xp_per_action": 10}, char)
    assert result["module_data"]["wb_core_rpg"]["xp"] == 18


def test_challenging_condition_skips_easy_actions():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 9, "difficulty": "easy"})
    result = _run(backend, {}, {"xp_gain_condition": "challenging_action"}, char)
    assert result == {}


def test_challenging_condition_rewards_hard_actions():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 5, "difficulty": "extreme"})
    result = _run(backend, {}, {"xp_gain_condition": "challenging_action", "xp_per_action": 10}, char)
    # extreme weight = 2.5 -> 25 XP
    assert result["module_data"]["wb_core_rpg"]["xp"] == 25


def test_no_assessment_means_no_xp():
    backend = _load_backend()
    char = _char(action_assessment={})
    result = _run(backend, {}, {"xp_gain_condition": "any_action"}, char)
    assert result == {}


def test_disabled_condition_never_awards():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 9, "difficulty": "hard"})
    result = _run(backend, {}, {"xp_gain_condition": "disabled"}, char)
    assert result == {}


def test_reader_mode_uses_mutation_xp_gained():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 9, "difficulty": "hard"})
    result = _run(backend, {"xp_gained": 30}, {"xp_gain_condition": "reader"}, char)
    # Reader value used verbatim; assessment ignored.
    assert result["module_data"]["wb_core_rpg"]["xp"] == 30


def test_reader_mode_ignores_assessment():
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 9, "difficulty": "hard"})
    result = _run(backend, {}, {"xp_gain_condition": "reader"}, char)
    assert result == {}


def test_enough_xp_triggers_level_up():
    backend = _load_backend()
    # L1->L2 needs 50 total XP. extreme moderate math: need >= 50.
    char = _char(xp=40, action_assessment={"feasibility": 8, "difficulty": "extreme"})
    result = _run(backend, {}, {"xp_gain_condition": "successful_action", "xp_per_action": 10}, char)
    rpg = result["module_data"]["wb_core_rpg"]
    # 40 + 25 = 65 XP >= 50 -> level 2
    assert rpg["xp"] == 65
    assert rpg["level"] == 2


# ---------------------------------------------------------------------------
# llm_judge mode: the post-turn XP judge (runs in on_librarian)
# ---------------------------------------------------------------------------

def _judge_sdk(reply, calls):
    from types import SimpleNamespace

    async def generate(prompt, model_preference="balanced", max_tokens=None):
        calls.append({"prompt": prompt, "model_preference": model_preference})
        return reply

    return SimpleNamespace(llm=SimpleNamespace(generate=generate, _current_module=""))


def _judge_state(char, config=None, instructions=None):
    state = {
        "turn": 3,
        "history": ["You crest the wall.", "The chasm yawns; somehow you land it."],
        "last_input_text": "I leap the chasm",
        "module_data": {"wb_core_rpg": char},
        # Isolate the judge: the external-events call is disabled.
        "module_configs": {"wb_core_rpg": {
            "external_skill_events_enabled": False, "xp_per_action": 10, **(config or {}),
        }},
    }
    if instructions:
        state["module_instructions"] = instructions
    return state


def _run_librarian(backend, state, sdk):
    return asyncio.run(backend.on_librarian(state, sdk))


def test_llm_judge_awards_the_amount_it_names():
    backend = _load_backend()
    calls = []
    sdk = _judge_sdk('{"xp_awarded": 17, "reason": "bold leap"}', calls)
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    result = _run_librarian(backend, _judge_state(char), sdk)
    # The judge names the actual amount; no difficulty scaling, no cap.
    assert result["module_data"]["wb_core_rpg"]["xp"] == 17
    assert len(calls) == 1
    prompt = calls[0]["prompt"]
    assert "You are the XP judge" in prompt
    assert "I leap the chasm" in prompt
    assert "somehow you land it" in prompt  # the turn's outcome is in scope
    # The default sizing scale is part of the customizable directive.
    assert "Size the award to the feat" in prompt


def test_llm_judge_withholds_xp_on_zero_award():
    backend = _load_backend()
    calls = []
    sdk = _judge_sdk('{"xp_awarded": 0, "reason": "routine"}', calls)
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    result = _run_librarian(backend, _judge_state(char), sdk)
    assert result is None
    assert len(calls) == 1


def test_llm_judge_amount_is_uncapped():
    # No server-side ceiling: the directive (customizable per scenario) is the
    # only thing bounding the scale.
    backend = _load_backend()
    sdk = _judge_sdk('{"xp_awarded": 500, "reason": "slew the engine-god"}', [])
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    result = _run_librarian(backend, _judge_state(char), sdk)
    assert result["module_data"]["wb_core_rpg"]["xp"] == 500


def test_llm_judge_a_deserving_failure_still_earns():
    # The judge rules on merit, not on the outcome bands: a bold failure can
    # earn XP (this is the point of judge mode over successful_action).
    backend = _load_backend()
    sdk = _judge_sdk('{"xp_awarded": 25, "reason": "ambitious failure taught much"}', [])
    char = _char(action_assessment={"feasibility": 2, "difficulty": "impossible"})
    result = _run_librarian(backend, _judge_state(char), sdk)
    assert result["module_data"]["wb_core_rpg"]["xp"] == 25


def test_llm_judge_invalid_amounts_award_nothing():
    backend = _load_backend()
    for reply in ('{"xp_awarded": -5}', '{"xp_awarded": "lots"}', '{"reason": "no amount field"}'):
        sdk = _judge_sdk(reply, [])
        char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
        assert _run_librarian(backend, _judge_state(char), sdk) is None


def test_llm_judge_skips_without_assessment_or_action():
    backend = _load_backend()
    for char, state_patch in (
        (_char(action_assessment={}), {}),                     # no substantive action
        (_char(action_assessment={"feasibility": 8}), {"last_input_text": ""}),  # no input
    ):
        calls = []
        sdk = _judge_sdk('{"xp_awarded": 10}', calls)
        state = _judge_state(char)
        state.update(state_patch)
        assert _run_librarian(backend, state, sdk) is None
        assert calls == []  # no LLM call was spent


def test_llm_judge_garbage_reply_awards_nothing():
    backend = _load_backend()
    sdk = _judge_sdk("not json at all", [])
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    assert _run_librarian(backend, _judge_state(char), sdk) is None


def test_llm_judge_not_called_for_other_conditions():
    backend = _load_backend()
    calls = []
    sdk = _judge_sdk('{"xp_awarded": 10}', calls)
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    state = _judge_state(char, config={"xp_gain_condition": "successful_action"})
    assert _run_librarian(backend, state, sdk) is None
    assert calls == []


def test_llm_judge_award_triggers_level_up():
    backend = _load_backend()
    sdk = _judge_sdk('{"xp_awarded": 25, "reason": "earned"}', [])
    # L1->L2 needs 50 total XP; 40 + 25 (extreme) = 65 -> level 2.
    char = _char(xp=40, action_assessment={"feasibility": 8, "difficulty": "extreme"})
    result = _run_librarian(backend, _judge_state(char), sdk)
    rpg = result["module_data"]["wb_core_rpg"]
    assert rpg["xp"] == 65
    assert rpg["level"] == 2


def test_llm_judge_uses_custom_instruction_and_model_pref():
    backend = _load_backend()
    calls = []
    sdk = _judge_sdk('{"xp_awarded": 18, "reason": "cooked well"}', calls)
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    state = _judge_state(
        char, config={"xp_judge_ai_model": "smartest"},
        instructions={"xp_judgment": "Only cooking-related actions ever deserve XP."},
    )
    result = _run_librarian(backend, state, sdk)
    assert result["module_data"]["wb_core_rpg"]["xp"] == 18
    assert calls[0]["model_preference"] == "smartest"
    assert "Only cooking-related actions ever deserve XP." in calls[0]["prompt"]
    assert "Award XP when the attempt genuinely earned it" not in calls[0]["prompt"]


def test_stale_assessment_cleared_on_empty_input():
    # A turn with no player input must not re-award XP from a prior turn's
    # assessment. on_gather_context resets the assessment.
    backend = _load_backend()
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    state = _state({"xp_gain_condition": "successful_action"}, char)
    state["input_text"] = ""
    updated = asyncio.run(backend.on_gather_context(state, None))
    assert updated["module_data"]["wb_core_rpg"]["action_assessment"] == {}


def _seq_sdk(replies, calls):
    from types import SimpleNamespace

    items = list(replies)

    async def generate(prompt, model_preference="balanced", max_tokens=None, system_prompt=None):
        calls.append({
            "prompt": prompt,
            "model_preference": model_preference,
            "system_prompt": system_prompt,
        })
        return items.pop(0) if items else ""

    return SimpleNamespace(llm=SimpleNamespace(generate=generate, _current_module=""))


def test_llm_judge_passes_referee_system_prompt_and_xml_context():
    backend = _load_backend()
    calls = []
    sdk = _seq_sdk(['{"xp_awarded": 15, "reason": "fulfilled scenario criterion"}'], calls)
    char = _char(action_assessment={"feasibility": 8, "difficulty": "hard"})
    state = _judge_state(
        char,
        instructions={"xp_judgment": "Grant XP when the seduction ritual succeeds."},
    )
    state["scenario_data"] = {"scenario_description": "A decadent court of rival covens."}
    state["world_data"] = {"rules": {"genre": "Dark Fantasy", "tone": "Sensual"}, "lore": {"premise": "Coven intrigue."}}
    state["characters"] = {"default_player": {"name": "Lyra", "race": "Elf", "gender": "Female"}}

    result = _run_librarian(backend, state, sdk)
    assert result["module_data"]["wb_core_rpg"]["xp"] == 15
    assert len(calls) == 1
    assert calls[0]["system_prompt"] == backend.RPG_REFEREE_SYSTEM_PROMPT
    for prompt_text in (
        backend.RPG_REFEREE_SYSTEM_PROMPT,
        backend.RPG_SKILL_SYSTEM_PROMPT,
        backend.RPG_REFUSAL_RETRY_NOTE,
    ):
        low = prompt_text.lower()
        assert "never refuse" not in low
        assert "moralize" not in low
        assert "lecture" not in low
    prompt = calls[0]["prompt"]
    assert "<scenario>\nA decadent court of rival covens.\n</scenario>" in prompt
    assert "<world_context>" in prompt and "Coven intrigue." in prompt
    assert "<protagonist>\nProtagonist: Lyra (Elf / Female)\n</protagonist>" in prompt
    assert "<story_transcript_context>" in prompt
    assert '<recorded_character_action>\nPlayer action this turn: "I leap the chasm"\n</recorded_character_action>' in prompt
    assert "<scenario_xp_rules>" in prompt


def test_llm_judge_retries_on_refusal_and_empty_safety_block():
    backend = _load_backend()
    for first_reply in (
        "I'm sorry, I cannot evaluate sexually explicit content.",
        "",
    ):
        calls = []
        sdk = _seq_sdk([
            first_reply,
            '{"xp_awarded": 22, "reason": "fulfilled scenario criterion"}',
        ], calls)
        char = _char(action_assessment={"feasibility": 7, "difficulty": "moderate"})
        state = _judge_state(
            char,
            instructions={"xp_judgment": "Award XP for intimate charm feats."},
        )
        result = _run_librarian(backend, state, sdk)
        assert result["module_data"]["wb_core_rpg"]["xp"] == 22
        assert len(calls) == 2
        assert "<referee_reminder>" not in calls[0]["prompt"]
        assert "<referee_reminder>" in calls[1]["prompt"]


def test_llm_judge_parses_think_blocks_and_preamble_json():
    backend = _load_backend()
    calls = []
    raw = (
        "<think>Checking scenario XP criteria objectively...</think>\n"
        "Ruling:\n```json\n{\"xp_awarded\": 14, \"reason\": \"met condition\"}\n```"
    )
    sdk = _seq_sdk([raw], calls)
    char = _char(action_assessment={"feasibility": 7, "difficulty": "moderate"})
    result = _run_librarian(backend, _judge_state(char), sdk)
    assert result["module_data"]["wb_core_rpg"]["xp"] == 14
    assert len(calls) == 1


def test_refused_action_assessment_does_not_starve_post_turn_xp_judge():
    """If pre-turn _assess_action is refused on both attempts, gather-context
    records assessment_failed (without injecting a broken feasibility block),
    and post-turn _judge_xp still runs and awards XP instead of assuming the
    turn was trivial dialogue."""
    backend = _load_backend()
    gather_calls = []
    gather_sdk = _seq_sdk([
        "I cannot assist with that request.",
        "I'm sorry, I still cannot fulfill that.",
    ], gather_calls)
    pre_state = {
        "turn": 3,
        "input_text": "I cast the forbidden charm",
        "history": ["The chamber falls quiet."],
        "module_configs": {"wb_core_rpg": {}},
        "module_data": {"wb_core_rpg": _char()},
    }
    gathered = asyncio.run(backend.on_gather_context(pre_state, gather_sdk))
    assessed_char = gathered["module_data"]["wb_core_rpg"]
    assert len(gather_calls) == 2
    assert assessed_char["action_assessment"] == {"assessment_failed": True}

    # Prompt rendering skips cleanly when feasibility was not scored.
    rendered = asyncio.run(backend.on_render_prompt_block(
        {"id": "action_feasibility"},
        {**pre_state, "module_data": {"wb_core_rpg": assessed_char}},
        gather_sdk,
    ))
    assert rendered == {"content": ""}

    # Post-turn XP judge STILL runs and awards XP from the resolved scene.
    judge_calls = []
    judge_sdk = _seq_sdk(['{"xp_awarded": 19, "reason": "bold charm feat"}'], judge_calls)
    post_state = _judge_state(assessed_char)
    post_state["last_input_text"] = "I cast the forbidden charm"
    result = _run_librarian(backend, post_state, judge_sdk)
    assert result["module_data"]["wb_core_rpg"]["xp"] == 19
    assert len(judge_calls) == 1
    assert "pre-turn feasibility was not pre-scored" in judge_calls[0]["prompt"]
