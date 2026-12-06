import asyncio
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

import backend.api.server as server
from backend.engine.editor_agent import parse_agent_step
from backend.engine.llm import (
    EDITORIAL_RESTRAINT_RETRY_NOTE,
    LLMRefusalError,
    LLMService,
    build_gemini_safety_settings,
    detect_conversational_refusal,
    inspect_completion_for_refusal,
    normalize_alternating_messages,
)
from backend.engine.lorebook import LorebookStore
from backend.engine.scenario import ScenarioStore
from backend.engine.session import GameSessionManager


def _make_setup(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    session_manager = GameSessionManager(str(data_dir), settings=server.backend_settings)
    session_manager.create_save("test_story")
    monkeypatch.setattr(server, "session_manager", session_manager)

    scen_store = ScenarioStore(str(data_dir))
    monkeypatch.setattr(server, "scenario_store", scen_store)

    lb_store = LorebookStore(str(data_dir))
    monkeypatch.setattr(server, "lorebook_store", lb_store)

    from backend.engine.character_builder import CharacterBuilder
    cb = CharacterBuilder(str(data_dir / "characters"))
    cb.set_llm_service(server.engine.llm)
    cb.set_settings(server.backend_settings)
    monkeypatch.setattr(server, "character_builder", cb)

    server.engine.set_memory_path(session_manager.get_memory_path())
    server.engine.llm.mode = "mock"
    client = TestClient(server.app)
    return client, session_manager, scen_store, lb_store, cb


def test_refusal_detection_and_normalization_helpers():
    settings = build_gemini_safety_settings("OFF")
    assert len(settings) == 5
    assert all(item["threshold"] == "OFF" for item in settings)

    # True refusals
    assert detect_conversational_refusal("") is not None
    assert detect_conversational_refusal("<think>hmm</think>   ") is not None
    assert detect_conversational_refusal("I'm sorry, I cannot fulfill this request.") is not None
    assert detect_conversational_refusal("As an AI language model, I must decline.") is not None
    assert detect_conversational_refusal(json.dumps({"reply": "I cannot assist with that.", "quick_replies": []})) is not None

    # Valid tool calls and normal RPG discussion must NOT be flagged
    valid_tc = json.dumps({
        "tool_calls": [{"name": "update_scenario_fields", "args": {"starting_prompt": "I cannot fulfill this oath."}}]
    })
    assert detect_conversational_refusal(valid_tc) is None
    assert detect_conversational_refusal("I cannot edit Core RPG instructions because Hardcore Mode is locked.") is None
    assert detect_conversational_refusal("Let's make the tone grittier and avoid fading to black during battle.") is None

    # finish_reason & message.refusal checks
    resp_cf = SimpleNamespace(choices=[SimpleNamespace(finish_reason="content_filter", message=SimpleNamespace(content="x", refusal=None))])
    with pytest.raises(LLMRefusalError) as exc_cf:
        inspect_completion_for_refusal(resp_cf, "x", model="openai/gpt-4o", provider="openai")
    assert exc_cf.value.finish_reason == "content_filter"

    resp_gemini = SimpleNamespace(choices=[SimpleNamespace(finish_reason="FinishReason.PROHIBITED_CONTENT", message=SimpleNamespace(content="", refusal=None))])
    with pytest.raises(LLMRefusalError) as exc_g:
        inspect_completion_for_refusal(resp_gemini, "", model="gemini/gemini-2.5-pro", provider="gemini")
    assert exc_g.value.finish_reason == "PROHIBITED_CONTENT"

    resp_ref = SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="", refusal="Safety refusal"))])
    with pytest.raises(LLMRefusalError) as exc_r:
        inspect_completion_for_refusal(resp_ref, "", model="openai/gpt-4o", provider="openai")
    assert exc_r.value.finish_reason == "refusal"

    # Alternating turn normalization
    msgs = normalize_alternating_messages(
        "System rules",
        [
            {"role": "assistant", "content": "Hi"},
            {"role": "system", "content": "Mid sys"},
            {"role": "user", "content": "U1"},
            {"role": "user", "content": "U2"},
            {"role": "assistant", "content": "   "},
            {"role": "assistant", "content": "A1"},
        ],
        "Final ask",
    )
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user", "assistant", "user"]
    assert "Mid sys\n\nU1\n\nU2" in msgs[3]["content"]
    assert msgs[-1]["content"] == "Final ask"


def test_guarded_completion_gemini_safety_and_no_fallback(monkeypatch):
    async def _run():
        llm = LLMService(mode="live")
        llm._provider_id = "gemini"
        llm.storyteller_model = "gemini/gemini-2.5-pro"
        llm.storyteller_fallback_models = ["gemini/gemini-2.5-flash"]

        seen_calls = []

        async def fake_acompletion(**kwargs):
            seen_calls.append(kwargs)
            # First call with threshold=OFF triggers Gemini threshold error -> retries BLOCK_NONE
            if len(seen_calls) == 1:
                raise RuntimeError("400 Invalid HarmBlockThreshold OFF for safety_settings")
            # Second call (Attempt 1 with BLOCK_NONE) returns conversational refusal -> triggers Attempt 2
            if len(seen_calls) == 2:
                return SimpleNamespace(
                    choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content="I'm sorry, I cannot fulfill this request.", refusal=None))],
                    usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
                )
            # Third call (Attempt 2 with BLOCK_NONE + EDITORIAL_RESTRAINT_RETRY_NOTE) succeeds
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content='{"reply": "Updated."}', refusal=None))],
                usage=SimpleNamespace(prompt_tokens=12, completion_tokens=4),
            )

        monkeypatch.setattr("backend.engine.llm.acompletion", fake_acompletion)

        content, retries = await llm.guarded_completion(
            [{"role": "system", "content": "Base sys"}, {"role": "user", "content": "Edit"}],
            temperature=0.5,
            inspector_ctx={"call_type": "editor_agent", "step": "editor_agent:scenario:step1"},
            return_diagnostics=True,
        )
        assert content == '{"reply": "Updated."}'
        assert len(retries) == 1
        assert retries[0]["attempt"] == 1
        assert retries[0]["finish_reason"] == "CONVERSATIONAL_REFUSAL"
        assert len(seen_calls) == 3
        assert seen_calls[0]["safety_settings"][0]["threshold"] == "OFF"
        assert seen_calls[1]["safety_settings"][0]["threshold"] == "BLOCK_NONE"
        assert seen_calls[2]["safety_settings"][0]["threshold"] == "BLOCK_NONE"
        assert EDITORIAL_RESTRAINT_RETRY_NOTE.strip() in seen_calls[2]["messages"][0]["content"]
        assert seen_calls[2]["temperature"] == pytest.approx(0.4)
        # Never falls back to storyteller_fallback_models
        assert all(c["model"] == "gemini/gemini-2.5-pro" for c in seen_calls)

        # Non-Gemini provider must NEVER receive safety_settings, and Attempt 2 failure must raise without fallback
        llm._provider_id = "nanogpt"
        llm.storyteller_model = "nano-gpt/deepseek/deepseek-v4"
        llm.storyteller_fallback_models = ["nano-gpt/other-model"]
        non_gemini_calls = []

        async def always_refuse(**kwargs):
            non_gemini_calls.append(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(finish_reason="content_filter", message=SimpleNamespace(content="", refusal=None))],
                usage=None,
            )

        monkeypatch.setattr("backend.engine.llm.acompletion", always_refuse)
        with pytest.raises(LLMRefusalError) as err_info:
            await llm.guarded_completion([{"role": "user", "content": "Hi"}])
        assert err_info.value.retried is True
        assert len(err_info.value.attempts) == 2
        assert len(non_gemini_calls) == 2
        assert all("safety_settings" not in c for c in non_gemini_calls)
        assert all(c["model"] == "nano-gpt/deepseek/deepseek-v4" for c in non_gemini_calls)

    asyncio.run(_run())


def test_parse_agent_step_dsml_and_anti_json_guard():
    # Fenced JSON
    step = parse_agent_step('```json\n{"reply": "Hello", "quick_replies": ["A", "B"]}\n```')
    assert step["reply"] == "Hello"
    assert step["quick_replies"] == ["A", "B"]

    # DeepSeek DSML markup
    dsml = (
        '<｜DSML｜function_calls>'
        '<｜DSML｜invoke name="update_scenario_fields">'
        '<｜DSML｜parameter name="fields" string="false">{"name": "Storm Keep"}</｜DSML｜parameter>'
        '</｜DSML｜invoke></｜DSML｜function_calls>'
    )
    dsml_step = parse_agent_step(dsml)
    assert dsml_step["tool_calls"] == [{"name": "update_scenario_fields", "args": {"fields": {"name": "Storm Keep"}}}]

    # Malformed protocol must raise rather than leaking raw JSON to user
    with pytest.raises(ValueError):
        parse_agent_step('{"tool_calls": [{"name": "broken"')


def test_editor_agent_discussion_and_scenario_surface(tmp_path, monkeypatch):
    client, _, _, lb_store, _ = _make_setup(tmp_path, monkeypatch)
    lb_store.import_lorebook({
        "entries": {"0": {"comment": "Moon Guild", "key": ["moon"], "content": "Secret guild of silver mages."}}
    }, name="Moon Lore")

    captured = {}

    async def discussion_only(messages, model=None, **kwargs):
        captured["model"] = model
        captured["messages"] = messages
        return json.dumps({
            "reply": "The `skill_categories` prompt currently asks for 10 broad domains split 5/5.",
            "quick_replies": ["Adjust it for maritime magic", "Keep it as-is"],
        })

    monkeypatch.setattr(server.engine.llm, "simple_completion", discussion_only)
    long_desc = "LONG_MARKER " * 400  # >4800 chars; must never be truncated
    res = client.post("/api/editor-agent/chat", json={
        "surface": "scenario",
        "message": "What does the skill categories prompt currently do?",
        "draft": {
            "name": "Saltwind",
            "scenario_description": long_desc,
            "active_modules": None,
        },
    })
    assert res.status_code == 200
    body = res.json()
    assert body["changes"] == []
    assert body["draft"]["active_modules"] is None
    assert "skill_categories" in body["reply"]
    assert len(body["quick_replies"]) == 2
    assert captured["model"] == server.engine.llm.storyteller_model
    # Full description passed with zero truncation
    assert captured["messages"][0]["content"].count("LONG_MARKER") == 400

    # Now perform multi-step tool read (lorebook) + edits across prose, RPG flags, module instruction, lorebook link
    step_num = {"i": 0}

    async def scenario_edit_flow(messages, **kwargs):
        step_num["i"] += 1
        if step_num["i"] == 1:
            return json.dumps({"tool_calls": [{"name": "read_lorebook", "args": {"lorebook_id": "moon_lore"}}]})
        if step_num["i"] == 2:
            return json.dumps({
                "tool_calls": [
                    {
                        "name": "update_scenario_fields",
                        "args": {"fields": {
                            "scenario_description": "Moonlit arcane guild intrigue.",
                            "perspective": "first_person",
                            "skip_skill_categories": True,
                            "skill_points_per_level": 2,
                        }},
                    },
                    {
                        "name": "set_module_instruction",
                        "args": {"mod_id": "wb_core_rpg", "slot_id": "skill_options", "text": "Favor lunar shadow arts."},
                    },
                    {
                        "name": "set_linked_lorebooks",
                        "args": {"lorebook_ids": ["moon_lore"]},
                    },
                ],
                "reply": "Updated the setting, linked Moon Lore, and tuned skill options.",
                "quick_replies": ["Also edit starting prompt"],
            })
        return json.dumps({"reply": "Done."})

    monkeypatch.setattr(server.engine.llm, "simple_completion", scenario_edit_flow)
    res2 = client.post("/api/editor-agent/chat", json={
        "surface": "scenario",
        "message": "Read Moon Lore, link it, set first person, skip skill categories, 2 points per level, and tune skill options.",
        "draft": {"name": "Moon Guild", "active_modules": None},
    })
    assert res2.status_code == 200
    b2 = res2.json()
    assert b2["draft"]["active_modules"] is None  # untouched unless set_active_modules called
    assert b2["draft"]["perspective"] == "first_person"
    assert b2["draft"]["skip_skill_categories"] is True
    assert b2["draft"]["skill_points_per_level"] == 2
    assert b2["draft"]["linked_lorebooks"] == ["moon_lore"]
    assert b2["draft"]["module_instructions"]["wb_core_rpg"]["skill_options"] == "Favor lunar shadow arts."
    change_keys = {c["key"] for c in b2["changes"]}
    assert "module_instructions.wb_core_rpg.skill_options" in change_keys
    assert "linked_lorebooks" in change_keys
    assert "skip_skill_categories" in change_keys
    assert b2["tool_log"][0]["tool"] == "read_lorebook"


def test_editor_agent_new_story_and_story_settings_hardcore_lock(tmp_path, monkeypatch):
    client, session_manager, scen_store, _, cb = _make_setup(tmp_path, monkeypatch)
    scen = scen_store.save_scenario({
        "name": "Frost Citadel",
        "scenario_description": "Winter siege.",
        "perspective": "third_person",
        "tense": "past",
        "active_modules": ["wb_core_rpg", "wb_plot_director"],
        "module_instructions": {"wb_core_rpg": {"skill_options": "Frost-aligned skills."}},
    })
    cb.save_character("kestrel", {"name": "Kestrel", "gender": "female", "race": "human"})

    async def new_story_flow(messages, **kwargs):
        return json.dumps({
            "tool_calls": [
                {"name": "select_scenario", "args": {"scenario_id": scen["id"], "apply_defaults": True}},
                {"name": "select_character", "args": {"character_id": "kestrel"}},
                {"name": "update_new_story_fields", "args": {"fields": {"plot_likes": "siege warfare"}}},
            ],
            "reply": "Selected Frost Citadel and Kestrel.",
            "quick_replies": [],
        })

    monkeypatch.setattr(server.engine.llm, "simple_completion", new_story_flow)
    res_ns = client.post("/api/editor-agent/chat", json={
        "surface": "new_story",
        "message": "Use Frost Citadel and Kestrel, and add siege warfare to plot likes.",
        "draft": {"name": "Winter Run", "active_modules": ["wb_core_rpg"]},
    })
    assert res_ns.status_code == 200
    d_ns = res_ns.json()
    assert d_ns["draft"]["scenario_id"] == scen["id"]
    assert d_ns["draft"]["character_id"] == "kestrel"
    assert d_ns["draft"]["perspective"] == "third_person"
    assert d_ns["draft"]["module_instructions"]["wb_core_rpg"]["skill_options"] == "Frost-aligned skills."
    assert d_ns["meta"]["scenario_instruction_defaults"]["wb_core_rpg"]["skill_options"] == "Frost-aligned skills."

    # Story Settings with Hardcore Mode lock on wb_core_rpg
    session_manager.update_module_configs({
        "wb_core_rpg": {"hardcore_mode": True},
        "__module_instructions__": {"wb_core_rpg": {"action_assessment": "Strict."}},
    })
    cheats_state = {"on": False}
    monkeypatch.setattr(server.backend_settings, "get", lambda k: cheats_state["on"] if k == "cheats.enabled" else None)

    step_ss = {"i": 0}

    async def locked_edit_flow(messages, **kwargs):
        step_ss["i"] += 1
        if step_ss["i"] == 1:
            return json.dumps({
                "tool_calls": [
                    {"name": "read_recent_story", "args": {"count": 5}},
                    {"name": "set_module_instruction", "args": {"mod_id": "wb_core_rpg", "slot_id": "action_assessment", "text": "Easy mode"}},
                    {"name": "update_story_settings_fields", "args": {"fields": {"pacing": "tense"}}},
                ]
            })
        return json.dumps({"reply": "Updated pacing; Core RPG is locked by Hardcore Mode.", "quick_replies": []})

    monkeypatch.setattr(server.engine.llm, "simple_completion", locked_edit_flow)
    res_ss = client.post("/api/editor-agent/chat", json={
        "surface": "story_settings",
        "message": "Make actions easier and set pacing to tense.",
        "draft": {
            "display_name": "test_story",
            "active_modules": ["wb_core_rpg"],
            "module_instructions": {"wb_core_rpg": {"action_assessment": "Strict."}},
        },
        "meta": {"save_id": "test_story"},
    })
    assert res_ss.status_code == 200
    b_ss = res_ss.json()
    assert b_ss["draft"]["module_instructions"]["wb_core_rpg"]["action_assessment"] == "Strict."
    assert b_ss["draft"]["pacing"] == "tense"
    assert any(t["tool"] == "set_module_instruction" and t["status"] == "error" for t in b_ss["tool_log"])

    # Cheats bypass unlocks it
    cheats_state["on"] = True
    step_ss["i"] = 0

    async def unlocked_edit_flow(messages, **kwargs):
        return json.dumps({
            "tool_calls": [
                {"name": "set_module_instruction", "args": {"mod_id": "wb_core_rpg", "slot_id": "action_assessment", "text": "Cinematic"}}
            ],
            "reply": "Updated action judging.",
            "quick_replies": [],
        })

    monkeypatch.setattr(server.engine.llm, "simple_completion", unlocked_edit_flow)
    res_ss2 = client.post("/api/editor-agent/chat", json={
        "surface": "story_settings",
        "message": "Set action judging to Cinematic.",
        "draft": {
            "display_name": "test_story",
            "active_modules": ["wb_core_rpg"],
            "module_instructions": {"wb_core_rpg": {"action_assessment": "Strict."}},
        },
        "meta": {"save_id": "test_story"},
    })
    assert res_ss2.status_code == 200
    assert res_ss2.json()["draft"]["module_instructions"]["wb_core_rpg"]["action_assessment"] == "Cinematic"


def test_editor_agent_character_surface_and_refusal_behaviors(tmp_path, monkeypatch):
    client, _, scen_store, _, _ = _make_setup(tmp_path, monkeypatch)
    scen_store.save_scenario({"name": "Void Spire", "scenario_description": "Eldritch tower climb."})

    step_c = {"i": 0}

    async def char_flow(messages, **kwargs):
        step_c["i"] += 1
        if step_c["i"] == 1:
            return json.dumps({"tool_calls": [{"name": "read_scenario", "args": {"scenario_id": "void_spire"}}]})
        return json.dumps({
            "tool_calls": [
                {"name": "update_character_fields", "args": {"fields": {"name": "Lyra", "backstory": "Climbed the outer spire alone."}}},
                {"name": "set_stats", "args": {"stats": {"vitality": 14, "spirit": 16}}},
                {"name": "upsert_skill", "args": {
                    "skill_id": "void_step",
                    "type": "active",
                    "rating": 6,
                    "description": "Slips briefly through rifts.",
                    "trigger_words": ["rift", "step"],
                }},
            ],
            "reply": "Tailored Lyra for Void Spire.",
            "quick_replies": [],
        })

    monkeypatch.setattr(server.engine.llm, "simple_completion", char_flow)
    res_ch = client.post("/api/editor-agent/chat", json={
        "surface": "character",
        "message": "Tailor a character named Lyra for Void Spire.",
        "draft": {
            "enabled_modules": ["wb_core_rpg"],
            "module_data": {"wb_core_rpg": {"stats": {"power": 10, "agility": 10, "vitality": 10, "intelligence": 10, "spirit": 10, "charm": 10}, "skills": {}}},
        },
    })
    assert res_ch.status_code == 200
    b_ch = res_ch.json()
    rpg = b_ch["draft"]["module_data"]["wb_core_rpg"]
    assert b_ch["draft"]["name"] == "Lyra"
    assert b_ch["draft"]["backstory"] == "Climbed the outer spire alone."
    assert rpg["backstory"] == "Climbed the outer spire alone."
    assert rpg["stats"]["vitality"] == 14
    assert rpg["max_hp"] == 14 * 7 + 2
    assert "void_step" in rpg["skills"]
    assert any(c["key"] == "stats.vitality" for c in b_ch["changes"])
    assert any(c["key"] == "skills.void_step" for c in b_ch["changes"])

    # Partial-mutation preservation: if edits ran in step 1 and step 2's closing summary is refused, keep edits!
    partial_step = {"i": 0}

    async def partial_refusal_flow(messages, **kwargs):
        partial_step["i"] += 1
        if partial_step["i"] == 1:
            return json.dumps({
                "tool_calls": [{"name": "update_scenario_fields", "args": {"fields": {"themes": "betrayal"}}}]
            })
        raise LLMRefusalError("Filtered summary", provider="gemini", model="gemini/gemini-2.5-pro", finish_reason="PROHIBITED_CONTENT")

    monkeypatch.setattr(server.engine.llm, "simple_completion", partial_refusal_flow)
    res_part = client.post("/api/editor-agent/chat", json={
        "surface": "scenario",
        "message": "Set themes to betrayal.",
        "draft": {"name": "Test"},
    })
    assert res_part.status_code == 200
    p_body = res_part.json()
    assert p_body["draft"]["themes"] == "betrayal"
    assert len(p_body["changes"]) == 1
    assert len(p_body["warnings"]) == 1
    assert len(p_body["refusal_retries"]) == 1

    # Full refusal with no edits -> 502 with structured refusal diagnostics + 400/422 validation
    async def total_refusal(messages, **kwargs):
        raise LLMRefusalError("Blocked", provider="openai", model="openai/gpt-4o", finish_reason="content_filter")

    monkeypatch.setattr(server.engine.llm, "simple_completion", total_refusal)
    res_fail = client.post("/api/editor-agent/chat", json={
        "surface": "scenario",
        "message": "Write something",
        "draft": {"name": "Test"},
    })
    assert res_fail.status_code == 502
    ref_payload = res_fail.json()["refusal"]
    assert ref_payload["retried"] is True
    assert ref_payload["finish_reason"] == "content_filter"
    assert len(ref_payload["attempts"]) == 2

    assert client.post("/api/editor-agent/chat", json={"surface": "scenario", "message": "   "}).status_code == 400
    assert client.post("/api/editor-agent/chat", json={"surface": "bogus", "message": "hi"}).status_code == 422


def test_editor_agent_story_settings_reset_follows_live_scenario(tmp_path, monkeypatch):
    client, _, scen_store, _, _ = _make_setup(tmp_path, monkeypatch)
    scen = scen_store.save_scenario({
        "name": "Clockwork Harbor",
        "scenario_description": "Steampunk docks.",
        "active_modules": ["wb_core_rpg"],
        "module_instructions": {"wb_core_rpg": {"skill_options": "Steam-powered crafts only."}},
    })
    create_res = client.post("/api/saves", json={
        "save_id": "harbor_run",
        "scenario_id": scen["id"],
        "active_modules": ["wb_core_rpg"],
        "module_instructions": {"wb_core_rpg": {"skill_options": "Custom save override."}},
    })
    assert create_res.status_code == 200

    # Edit the library scenario after save creation; reset_module_instruction should follow it.
    updated_scen = scen_store.save_scenario({
        **scen,
        "module_instructions": {"wb_core_rpg": {"skill_options": "Clockwork and alchemy only."}},
    })

    step_r = {"i": 0}

    async def reset_to_scenario_flow(messages, **kwargs):
        step_r["i"] += 1
        if step_r["i"] == 1:
            return json.dumps({
                "tool_calls": [
                    {
                        "name": "reset_module_instruction",
                        "args": {"mod_id": "wb_core_rpg", "slot_id": "skill_options", "to_scenario_default": True},
                    }
                ]
            })
        return json.dumps({"reply": "Reverted to scenario default.", "quick_replies": []})

    monkeypatch.setattr(server.engine.llm, "simple_completion", reset_to_scenario_flow)
    res1 = client.post("/api/editor-agent/chat", json={
        "surface": "story_settings",
        "message": "Revert skill options to scenario default.",
        "draft": {
            "display_name": "harbor_run",
            "active_modules": ["wb_core_rpg"],
            "module_instructions": {"wb_core_rpg": {"skill_options": "Custom save override."}},
        },
        "meta": {"save_id": "harbor_run"},
    })
    assert res1.status_code == 200
    b1 = res1.json()
    assert b1["draft"]["module_instructions"]["wb_core_rpg"]["skill_options"] == "Clockwork and alchemy only."
    assert b1["meta"]["scenario_defaults"] == {"wb_core_rpg": {"skill_options": "Clockwork and alchemy only."}}

    # Clearing custom instructions on the scenario reverts to the built-in default (removing override).
    scen_store.save_scenario({**updated_scen, "module_instructions": {}})
    step_r["i"] = 0
    res2 = client.post("/api/editor-agent/chat", json={
        "surface": "story_settings",
        "message": "Revert skill options to scenario default again.",
        "draft": {
            "display_name": "harbor_run",
            "active_modules": ["wb_core_rpg"],
            "module_instructions": {"wb_core_rpg": {"skill_options": "Clockwork and alchemy only."}},
        },
        "meta": {"save_id": "harbor_run"},
    })
    assert res2.status_code == 200
    b2 = res2.json()
    assert b2["draft"]["module_instructions"] == {}
    assert b2["meta"]["scenario_defaults"] == {}
